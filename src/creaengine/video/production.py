"""Production state and the deterministic coordinator.

The coordinator only SCHEDULES jobs and OBSERVES them. Running, staging, validation, review,
promotion, approval and recovery all stay in the runtime. It never resubmits on its own: a failed,
rejected or stale step waits for an explicit `rebuild`.
"""
from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

from .. import jobs
from ..errors import AbError
from ..paths import safe_read_path
from ..registry import Registry
from ..store import canonical, crea_command, migrate, tx
from ..workspaces import get_workspace, workspace_keys
from . import shorts
from .series import load_series

SCHEMA_V1 = [
    """CREATE TABLE productions(id TEXT PRIMARY KEY, workspace TEXT NOT NULL, topic TEXT NOT NULL,
       workflow TEXT NOT NULL, series TEXT NOT NULL, settings_json TEXT NOT NULL, created_at REAL NOT NULL)""",
    """CREATE TRIGGER productions_frozen BEFORE UPDATE ON productions
       BEGIN SELECT RAISE(ABORT, 'a production snapshot is immutable'); END""",
    """CREATE TABLE production_steps(production_id TEXT NOT NULL REFERENCES productions(id), step TEXT NOT NULL,
       position INTEGER NOT NULL, deps_json TEXT NOT NULL, generation INTEGER NOT NULL DEFAULT 1,
       job_id TEXT REFERENCES jobs(id), state TEXT NOT NULL DEFAULT 'waiting', reason TEXT,
       stale TEXT, accepted_json TEXT, manual INTEGER NOT NULL DEFAULT 0, retired INTEGER NOT NULL DEFAULT 0,
       PRIMARY KEY(production_id, step))""",
    """CREATE TABLE production_jobs(production_id TEXT NOT NULL, step TEXT NOT NULL, generation INTEGER NOT NULL,
       job_id TEXT NOT NULL UNIQUE REFERENCES jobs(id), inputs_json TEXT NOT NULL, created_at REAL NOT NULL,
       PRIMARY KEY(production_id, step, generation))""",
    """CREATE TABLE production_events(seq INTEGER PRIMARY KEY AUTOINCREMENT, production_id TEXT NOT NULL,
       step TEXT, ts REAL NOT NULL, kind TEXT NOT NULL, data_json TEXT NOT NULL, job_event INTEGER UNIQUE)""",
    """CREATE TRIGGER production_events_no_update BEFORE UPDATE ON production_events
       BEGIN SELECT RAISE(ABORT, 'production history is append-only'); END""",
    """CREATE TRIGGER production_events_no_delete BEFORE DELETE ON production_events
       BEGIN SELECT RAISE(ABORT, 'production history is append-only'); END""",
]

UNSTARTED = ("awaiting_approval", "queued", "needs_manual")          # safe to cancel: nothing was spent
IN_FLIGHT = ("leased", "running", "validating", "awaiting_review", "promoting", "outcome_unknown")


class _Lost(Exception):
    """Another coordinator or a rebuild got there first."""


def ensure_schema(conn) -> None:
    migrate(conn, "video.production", [SCHEMA_V1])


def _event(conn, pid, step, kind, data, clock, job_event=None) -> None:
    conn.execute("INSERT OR IGNORE INTO production_events(production_id,step,ts,kind,data_json,job_event) "
                 "VALUES(?,?,?,?,?,?)", (pid, step, clock(), kind, canonical(data), job_event))


def _production(conn, pid: str, workspace=None) -> dict:
    """With `workspace`, a production elsewhere looks exactly like a missing one."""
    ensure_schema(conn)
    r = conn.execute("SELECT * FROM productions WHERE id=?", (pid,)).fetchone()
    if r is None or (workspace is not None and
                     r["workspace"] not in workspace_keys(conn, get_workspace(conn, workspace).path)):
        raise AbError("E_NOT_FOUND", f"no such production {pid}")
    return {**dict(r), "settings": json.loads(r["settings_json"])}


def _steps(conn, pid: str, *, retired=False) -> dict[str, dict]:
    q = "SELECT * FROM production_steps WHERE production_id=?" + ("" if retired else " AND retired=0")
    return {r["step"]: {**dict(r), "deps": json.loads(r["deps_json"]),
                        "accepted": json.loads(r["accepted_json"] or "null")}
            for r in conn.execute(q + " ORDER BY position, step", (pid,))}


def create(conn, workspace, series: str, topic: str, *, clock=time.time) -> str:
    ensure_schema(conn)
    if not (topic or "").strip():
        raise AbError("E_BAD_REQUEST", "a production needs a topic")
    ws = get_workspace(conn, workspace)
    settings = load_series(ws, series)
    pid = jobs.new_id("prd")
    with tx(conn):
        conn.execute("INSERT INTO productions VALUES(?,?,?,?,?,?,?)",
                     (pid, str(ws.path), topic.strip(), shorts.WORKFLOW, series, canonical(settings), clock()))
        for i, (step, deps) in enumerate(shorts.BASE_STEPS.items()):
            position = 100 if step == "assemble" else i
            conn.execute("INSERT INTO production_steps(production_id,step,position,deps_json) VALUES(?,?,?,?)",
                         (pid, step, position, json.dumps(deps)))
        _event(conn, pid, None, "created", {"series": series, "workflow": shorts.WORKFLOW}, clock)
    return pid


# ---------------------------------------------------------------- observing

def _intact(ws_path, artifacts) -> str | None:
    for a in artifacts:
        try:
            p = safe_read_path(ws_path, a["path"])
            if p.is_symlink() or jobs.sha256_file(p) != a["sha256"]:
                return a["path"]
        except (AbError, OSError):
            return a["path"]
    return None


def _observe(conn, prod: dict, step: dict, steps: dict, ws_path) -> tuple[str, str | None, list | None]:
    """(state, reason, accepted artifacts) for one step, from its job and its dependencies."""
    if step["job_id"]:
        job = jobs.get_job(conn, step["job_id"])
        state, error = job["state"], job["error"] or {}
        if state == "outcome_unknown":
            return "outcome_unknown", "it is unknown whether the run happened or was charged", None
        if step["stale"]:
            return "stale", step["stale"], step["accepted"]
        if state == "awaiting_approval":
            return "needs_approval", "this job spends usage and needs the owner's approval", None
        if state == "needs_manual":
            return "needs_manual", "waiting for the files to be supplied by hand", None
        if state == "awaiting_review":
            return "needs_review", "output is staged and waiting for review", None
        if state == "promoting" and error.get("code"):
            return "blocked", f"promotion is blocked: {error.get('message')}", None
        if state == "succeeded":
            accepted = step["accepted"] or sorted(
                ({"path": a["final_path"], "sha256": a["sha256"], "artifact_id": a["id"], "job_id": job["id"]}
                 for a in job["artifacts"] if a["state"] == "promoted"), key=lambda a: a["path"])
            changed = _intact(ws_path, accepted)
            if changed:
                return "blocked", f"accepted file is missing or was changed: {changed}", accepted
            return "accepted", None, accepted
        if state in ("failed", "cancelled", "denied"):
            rejected = error.get("code") == "E_REVIEW_REJECTED"
            return ("rejected" if rejected else "failed"), (error.get("message") or f"job {state}"), None
        if state == "queued":
            return "queued", "waiting for a worker to start it", None
        if state in ("validating", "promoting"):
            return "finishing", "output is being checked or saved", None
        return "executing", None, None
    if step["stale"]:
        return "stale", step["stale"], None
    waiting = [d for d in step["deps"] if steps.get(d, {}).get("state") != "accepted"]
    if waiting:
        return "waiting", "waiting for " + ", ".join(waiting), None
    return "ready", None, None


def _expand(conn, prod: dict, steps: dict, ws_path, clock) -> bool:
    """Create the per-scene steps of the accepted storyboard; retire scenes it no longer has."""
    board = steps["storyboard"]
    if board["state"] != "accepted":
        return False
    plan = json.loads(safe_read_path(ws_path, board["accepted"][0]["path"]).read_bytes())
    wanted = shorts.scene_steps(plan)
    existing = _steps(conn, prod["id"], retired=True)
    changed = False
    for i, (step, deps) in enumerate(wanted.items()):
        old = existing.get(step)
        if old is None:
            conn.execute("INSERT INTO production_steps(production_id,step,position,deps_json) VALUES(?,?,?,?)",
                         (prod["id"], step, 10 + i, json.dumps(deps)))
            changed = True
        elif old["retired"] or old["deps"] != deps:
            conn.execute("UPDATE production_steps SET retired=0, deps_json=? WHERE production_id=? AND step=?",
                         (json.dumps(deps), prod["id"], step))
            changed = True
    for step, old in existing.items():
        if ":" in step and step not in wanted and not old["retired"]:
            conn.execute("UPDATE production_steps SET retired=1 WHERE production_id=? AND step=?",
                         (prod["id"], step))
            _event(conn, prod["id"], step, "retired", {"reason": "scene no longer in the storyboard"}, clock)
            changed = True
    return changed


def _cancel_superseded(conn, pid: str, clock) -> None:
    """A job that is stale, replaced or retired must not stay approvable or runnable."""
    rows = conn.execute(
        "SELECT p.job_id FROM production_jobs p JOIN jobs j ON j.id=p.job_id "
        "LEFT JOIN production_steps s ON s.production_id=p.production_id AND s.job_id=p.job_id "
        "AND s.stale IS NULL AND s.retired=0 WHERE p.production_id=? AND s.job_id IS NULL "
        f"AND j.state IN ({','.join('?' * len(UNSTARTED))})", (pid, *UNSTARTED)).fetchall()
    for r in rows:
        try:
            jobs.cancel(conn, r["job_id"], by="coordinator", clock=clock)
        except AbError:
            pass                                   # it moved on meanwhile; the next tick looks again


def sync(conn, pid: str, *, clock=time.time) -> None:
    """Record what the runtime did since the last look. Never creates a job."""
    prod = _production(conn, pid)
    ws_path = get_workspace(conn, prod["workspace"]).path
    _cancel_superseded(conn, pid, clock)
    with tx(conn):
        for row in conn.execute(                                   # review history, including re-reviews
                "SELECT e.seq, e.kind, e.data_json, p.step, p.job_id FROM job_events e JOIN production_jobs p "
                "ON p.job_id=e.job_id WHERE p.production_id=? AND e.kind LIKE 'review\\_%' ESCAPE '\\' "
                "ORDER BY e.seq", (pid,)).fetchall():
            data = {"job_id": row["job_id"], "note": json.loads(row["data_json"]).get("note", "")}
            _event(conn, pid, row["step"], row["kind"], data, clock, job_event=row["seq"])
        while True:
            steps = _steps(conn, pid)
            for name in _in_order(steps):
                step = steps[name]
                state, reason, accepted = _observe(conn, prod, step, steps, ws_path)
                if state == "ready" and step["state"] == "blocked":
                    state, reason = "blocked", step["reason"]       # scheduling will try again
                if state == "accepted" and step["state"] != "accepted":
                    _event(conn, pid, name, "accepted", {"outputs": accepted}, clock)
                conn.execute("UPDATE production_steps SET state=?, reason=?, accepted_json=? "
                             "WHERE production_id=? AND step=?",
                             (state, reason, json.dumps(accepted) if accepted else None, pid, name))
                step.update(state=state, reason=reason, accepted=accepted)
            if not _expand(conn, prod, steps, ws_path, clock):
                break


def _in_order(steps: dict) -> list[str]:
    done, order = set(), []

    def visit(name):
        if name in done or name not in steps:
            return
        done.add(name)
        for d in steps[name]["deps"]:
            visit(d)
        order.append(name)

    for name in steps:
        visit(name)
    return order


# ---------------------------------------------------------------- scheduling

def _schedule(conn, prod: dict, name: str, registry: Registry, clock) -> str:
    pid, steps = prod["id"], _steps(conn, prod["id"])
    step, kind = steps[name], shorts.kind(name)
    ws = get_workspace(conn, prod["workspace"])
    accepted = {d: steps[d]["accepted"] for d in step["deps"]}
    hashes = {a["path"]: a["sha256"] for arts in accepted.values() for a in arts}

    def read(path: str) -> bytes:
        data = safe_read_path(ws.path, path).read_bytes()
        if hashlib.sha256(data).hexdigest() != hashes[path]:
            raise AbError("E_INPUT_CHANGED", f"{path} changed after it was accepted")
        return data

    args = shorts.job_args(step=name, generation=step["generation"], production=pid, topic=prod["topic"],
                           settings=prod["settings"], accepted=accepted, read=read,
                           adjust=adjustments(conn, pid))
    for rel, want in args["inputs"].items():
        if _intact(ws.path, [{"path": rel, "sha256": want}]):
            raise AbError("E_INPUT_CHANGED", f"input {rel} is missing or changed since it was pinned")
    wanted = "manual" if step["manual"] or kind in shorts.MANUAL_ONLY else \
        prod["settings"]["adapters"].get(shorts.ADAPTER_KEY[kind])
    cap_id = registry.capability_for_type(args["type_"])
    if wanted and registry.get(cap_id, wanted) is None:
        raise AbError("E_NO_CAPABILITY", f"capabilities.toml has no '{wanted}' adapter for {cap_id}")
    cap = args["spec"].get("max_credits")
    if wanted == "flow-mcp" and not (isinstance(cap, int) and cap > 0):     # fail before asking for approval
        raise AbError("E_BAD_REQUEST", "the series needs [clip] max_credits to use flow-mcp")

    def link(c, job_id):
        now = _steps(c, pid)
        me = now.get(name)
        if (me is None or me["job_id"] or me["stale"] or me["generation"] != step["generation"] or
                any(now[d]["state"] != "accepted" or now[d]["accepted"] != accepted[d] for d in step["deps"])):
            raise _Lost
        c.execute("UPDATE production_steps SET job_id=?, state='queued', reason=NULL "
                  "WHERE production_id=? AND step=?", (job_id, pid, name))
        c.execute("INSERT INTO production_jobs VALUES(?,?,?,?,?,?)",
                  (pid, name, step["generation"], job_id, canonical(args["inputs"]), clock()))
        _event(c, pid, name, "scheduled", {"job_id": job_id, "generation": step["generation"]}, clock)

    job, _ = jobs.submit(conn, registry=registry, ws=ws, prefer=[wanted] if wanted else None,
                         link=link, clock=clock, **args)
    return job["id"]


def advance(conn, pid: str, *, registry: Registry, workspace=None, clock=time.time) -> dict:
    """Schedule every eligible step once. Safe to repeat, concurrently and after a crash."""
    prod = _production(conn, pid, workspace)
    sync(conn, pid, clock=clock)
    scheduled = []
    for name, step in _steps(conn, pid).items():
        if step["job_id"] or step["state"] not in ("ready", "blocked"):
            continue
        try:
            scheduled.append({"step": name, "job": _schedule(conn, prod, name, registry, clock)})
        except _Lost:
            continue
        except (AbError, OSError, ValueError, KeyError, StopIteration) as e:
            with tx(conn):
                current = _steps(conn, pid).get(name)
                if current and not current["job_id"]:
                    why = f"{e.code}: {e.message}" if isinstance(e, AbError) else f"{type(e).__name__}: {e}"
                    conn.execute("UPDATE production_steps SET state='blocked', reason=? "
                                 "WHERE production_id=? AND step=?", (why, pid, name))
    sync(conn, pid, clock=clock)
    return {"scheduled": scheduled, **status(conn, pid)}


def list_productions(conn, workspace) -> list[dict]:
    ensure_schema(conn)
    keys = workspace_keys(conn, get_workspace(conn, workspace).path)
    rows = conn.execute(f"SELECT id, topic, series, workflow FROM productions WHERE workspace IN "
                        f"({','.join('?' * len(keys))}) ORDER BY created_at, id", keys).fetchall()
    return [dict(r) for r in rows]


def resume(conn, workspace, *, registry: Registry, clock=time.time) -> list[dict]:
    """Pick up every unfinished production from persisted state."""
    out = []
    for p in list_productions(conn, workspace):
        if status(conn, p["id"])["status"] != "complete":
            r = advance(conn, p["id"], registry=registry, clock=clock)
            out.append({k: r[k] for k in ("id", "topic", "status", "scheduled", "next")})
    return out


# ---------------------------------------------------------------- assembly adjustments

def adjustments(conn, pid: str) -> dict:
    """Render-only choices made after the storyboard. Later ones win."""
    out = {"fit": None, "clips": {}, "scenes": {}}
    for r in conn.execute("SELECT data_json FROM production_events WHERE production_id=? AND kind='adjusted' "
                          "ORDER BY seq", (pid,)):
        d = json.loads(r["data_json"])
        out["fit"] = d.get("fit") or out["fit"]
        out["clips"].update(d.get("clips") or {})
        for scene, change in (d.get("scenes") or {}).items():
            out["scenes"].setdefault(scene, {}).update(change)
    return out


def adjust(conn, pid: str, *, fit: str | None = None, clips: dict | None = None,
           scenes: dict | None = None, by: str = "owner",
           workspace=None, clock=time.time) -> dict:
    """Change how the final video is put together. Touches no accepted work and spends nothing."""
    _production(conn, pid, workspace)
    sync(conn, pid, clock=clock)
    clips, scenes = clips or {}, scenes or {}
    if fit not in (None, "contain", "cover", "extend"):
        raise AbError("E_BAD_REQUEST", "fit must be contain, cover or extend")
    with tx(conn):
        steps = _steps(conn, pid)
        for scene, change in clips.items():
            if f"clip:{scene}" not in steps:
                raise AbError("E_NOT_FOUND", f"production has no clip for scene {scene}")
            if set(change) - {"trim", "speed"} or not all(float(v) > 0 for v in change.values()):
                raise AbError("E_BAD_REQUEST", "a clip takes positive trim and speed values")
        for scene, change in scenes.items():
            if f"image:{scene}" not in steps:
                raise AbError("E_NOT_FOUND", f"production has no scene {scene}")
            if (set(change) - {"push", "label_y", "label_from", "label_green"} or not 1 <= float(change.get("push", 1)) <= 2
                    or not 0.05 <= float(change.get("label_y", 0.1)) <= 0.95 or float(change.get("label_from", 0)) < 0):
                raise AbError("E_BAD_REQUEST", "a scene takes push (1 to 2), label_y (0.05 to 0.95), label_from, label_green")
        if not fit and not clips and not scenes:
            raise AbError("E_BAD_REQUEST", "nothing to adjust")
        if steps["assemble"]["job_id"]:
            raise AbError("E_BAD_TRANSITION", "the video already has a build job",
                          hint=f"first: `{crea_command(conn, 'production', 'rebuild', pid, 'assemble')}`")
        _event(conn, pid, "assemble", "adjusted", {"fit": fit, "clips": clips, "scenes": scenes, "by": by}, clock)
    return status(conn, pid)


# ---------------------------------------------------------------- rebuild

def rebuild(conn, pid: str, step_names: list[str] | None = None, *, stale: bool = False, manual: bool = False,
            by: str = "owner", workspace=None, clock=time.time) -> dict:
    """The explicit decision to make new work. Old jobs and files are kept; spend needs a fresh approval."""
    _production(conn, pid, workspace)
    sync(conn, pid, clock=clock)
    with tx(conn):
        steps = _steps(conn, pid)
        targets = list(step_names or [])
        if stale:
            targets += [n for n, s in steps.items() if s["stale"] and n not in targets]
        if not targets:
            raise AbError("E_BAD_REQUEST", "name a step to rebuild, or ask for the stale ones")
        for name in targets:
            if name not in steps:
                raise AbError("E_NOT_FOUND", f"production has no step {name}")
            job_state = jobs.get_job(conn, steps[name]["job_id"])["state"] if steps[name]["job_id"] else None
            if job_state is None and not steps[name]["stale"]:
                raise AbError("E_BAD_TRANSITION", f"{name} has not been made yet")
            if job_state in IN_FLIGHT:
                raise AbError("E_BAD_TRANSITION", f"{name} cannot be rebuilt while its job is {job_state}",
                              hint=f"review it, wait for it, or resolve it with "
                                   f"`{crea_command(conn, 'recover', steps[name]['job_id'])}` first")
        affected, frontier = set(), set(targets)
        while frontier:
            frontier = {n for n, s in steps.items() if n not in affected and frontier & set(s["deps"])}
            affected |= frontier
        for name in affected - set(targets):
            if steps[name]["job_id"]:
                why = f"{', '.join(sorted(targets))} is being rebuilt"
                conn.execute("UPDATE production_steps SET stale=?, state='stale', reason=? "
                             "WHERE production_id=? AND step=?", (why, why, pid, name))
                _event(conn, pid, name, "stale", {"because": sorted(targets)}, clock)
        for name in targets:
            _event(conn, pid, name, "rebuild_requested",
                   {"by": by, "manual": manual, "superseded_job": steps[name]["job_id"],
                    "superseded_outputs": steps[name]["accepted"]}, clock)
            conn.execute("UPDATE production_steps SET generation=generation+1, job_id=NULL, state='waiting', "
                         "reason=NULL, stale=NULL, accepted_json=NULL, manual=? WHERE production_id=? AND step=?",
                         (int(manual), pid, name))
    sync(conn, pid, clock=clock)
    return status(conn, pid)


# ---------------------------------------------------------------- status

def _action(conn, step: dict, name: str, pid: str, ws_path: Path, job: dict | None) -> str | None:
    """What to do next, as commands that work against the same state directory."""
    def cmd(*args):
        return f"`{crea_command(conn, *args)}`"

    jid = job["id"] if job else None
    state = step["state"]
    if state == "ready":
        return cmd("production", "advance", pid)
    if state == "needs_approval":
        return f"owner, in a terminal: {cmd('approve', jid)}"
    if state == "needs_manual":
        names = ", ".join(Path(o).name for o in job["outputs"])
        return (f"save {names} into {ws_path / '.agentbridge' / 'inbox' / jid} "
                f"(instructions: {ws_path / '.agentbridge' / 'outbox' / (jid + '.md')}), "
                f"then {cmd('worker', '--once')}")
    if state == "needs_review":
        return f"{cmd('review', jid, 'accept')} or {cmd('review', jid, 'reject')}"
    if state in ("queued", "executing", "finishing"):
        return cmd("worker", "--once")
    if state == "outcome_unknown":
        return f"owner, in a terminal: {cmd('recover', jid)}"
    if state in ("failed", "rejected"):
        return cmd("production", "rebuild", pid, name)
    if state == "stale":
        return cmd("production", "rebuild", pid, "--stale")
    if state == "blocked":
        if job and job["state"] == "promoting":
            return f"owner, in a terminal: {cmd('allow-versioned', jid)}, or {cmd('cancel', jid)}"
        if job:
            return f"restore the file, or {cmd('production', 'rebuild', pid, name)}"
        return f"fix the cause, then {cmd('production', 'advance', pid)}"
    return None


def status(conn, pid: str, *, history: bool = False, workspace=None) -> dict:
    """Read-only: the state recorded by the last sync."""
    prod = _production(conn, pid, workspace)
    ws_path = Path(prod["workspace"])
    rows, blocked = [], []
    steps = _steps(conn, pid)
    for name in _in_order(steps):
        s = steps[name]
        job = jobs.get_job(conn, s["job_id"]) if s["job_id"] else None
        row = {"step": name, "state": s["state"], "job": s["job_id"],
               "attempts": job["attempt"] if job else 0,
               "outputs": [{"path": a["path"], "sha256": a["sha256"]} for a in s["accepted"] or []],
               "reason": s["reason"], "action": _action(conn, s, name, pid, ws_path, job)}
        rows.append(row)
        if s["state"] not in ("accepted", "waiting"):
            blocked.append({k: row[k] for k in ("step", "state", "reason", "action")})
    urgency = ("outcome_unknown", "blocked", "failed", "rejected", "needs_approval", "needs_manual",
               "needs_review", "ready", "executing", "finishing", "queued", "stale")       # stale waits until upstream is settled
    blocked.sort(key=lambda b: urgency.index(b["state"]))
    complete = bool(rows) and all(r["state"] == "accepted" for r in rows)
    out = {"id": pid, "topic": prod["topic"], "series": prod["series"], "workflow": prod["workflow"],
           "status": "complete" if complete else (blocked[0]["state"] if blocked else "waiting"),
           "next": blocked[0] if blocked else None, "steps": rows}
    if history:
        out["settings"] = prod["settings"]
        out["history"] = [{"step": e["step"], "kind": e["kind"], "at": e["ts"], **json.loads(e["data_json"])}
                          for e in conn.execute("SELECT * FROM production_events WHERE production_id=? "
                                                "ORDER BY seq", (pid,))]
        out["jobs"] = [{"step": r["step"], "generation": r["generation"], "job": r["job_id"],
                        "inputs": json.loads(r["inputs_json"]),
                        "attempts": [{"n": a["n"], "state": a["state"]}
                                     for a in jobs.get_job(conn, r["job_id"])["attempts"]]}
                       for r in conn.execute("SELECT * FROM production_jobs WHERE production_id=? "
                                             "ORDER BY created_at", (pid,))]
    return out
