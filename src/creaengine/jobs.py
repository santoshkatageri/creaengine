"""Job state machine, idempotent submit, approvals, claims/leases, review, cancel.

Every transition runs in one BEGIN IMMEDIATE transaction together with its audit event.
"""
from __future__ import annotations

import hashlib
import json
import secrets
import time
from pathlib import Path

from .errors import AbError
from .paths import check_output_rel, safe_read_path
from .registry import Capability, Registry
from .store import append_event, canonical, sha256_text, tx
from .workspaces import Workspace

TERMINAL = {"succeeded", "failed", "cancelled", "denied"}
ACTIVE_ATTEMPT = ("reserved", "started")
UNSETTLED_ATTEMPT = ("reserved", "started", "unknown")
ALLOWED = {
    "awaiting_approval": {"queued", "denied", "cancelled"},
    "queued": {"leased", "cancelled", "awaiting_approval", "failed"},
    "leased": {"running", "queued", "awaiting_approval", "outcome_unknown", "cancelled", "failed"},
    "running": {"validating", "needs_manual", "queued", "outcome_unknown", "failed", "cancelled"},
    "needs_manual": {"validating", "cancelled", "failed"},
    "validating": {"awaiting_review", "failed", "outcome_unknown"},
    "awaiting_review": {"promoting", "queued", "awaiting_approval", "failed", "cancelled"},
    "promoting": {"succeeded", "cancelled"},
    "outcome_unknown": {"validating", "awaiting_approval", "queued", "failed"},
}
_TERMINAL_SQL = "('failed','cancelled','denied')"


def new_id(prefix: str) -> str:
    return f"{prefix}_{int(time.time() * 1000):011x}{secrets.token_hex(5)}"


def _j(s):
    return json.loads(s) if s else None


def _row_to_job(r) -> dict:
    return {
        "id": r["id"], "schema": r["schema"], "idempotency_key": r["idempotency_key"],
        "workspace": r["workspace"], "type": r["type"], "capability": r["capability"],
        "adapter": r["adapter"], "cost": r["cost"], "source": _j(r["source_json"]),
        "spec": _j(r["spec_json"]), "outputs": _j(r["outputs_json"]),
        "inputs": _j(r["inputs_json"]), "policy": _j(r["policy_json"]),
        "job_hash": r["job_hash"], "state": r["state"], "attempt": r["attempt"],
        "max_attempts": r["max_attempts"], "cancel_requested": bool(r["cancel_requested"]),
        "error": _j(r["error_json"]), "review": _j(r["review_json"]),
        "created_at": r["created_at"], "updated_at": r["updated_at"],
    }


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def compute_job_hash(job: dict, cap: Capability) -> str:
    """Hash of everything an approval covers: inputs AND execution settings."""
    return sha256_text(canonical({
        "workspace": job["workspace"], "type": job["type"], "spec": job["spec"],
        "outputs": job["outputs"], "inputs": job["inputs"], "source": job["source"],
        "policy": job["policy"], "capability": cap.id, "adapter": cap.adapter,
        "cost": cap.cost, "approval": cap.approval, "timeout_s": cap.timeout_s,
        "concurrency": cap.concurrency, "options": cap.option_dict, "exec": cap.exec_fingerprint,
    }))


def spend_key(job: dict, cap: Capability) -> str:
    """Ignores job id so a NEW job for the same work collides with an unsettled old one."""
    return sha256_text(canonical({
        "workspace": job["workspace"], "capability": cap.id, "adapter": cap.adapter,
        "spec": job["spec"], "source": job["source"], "outputs": job["outputs"],
        "inputs": job["inputs"]}))


# ---------------------------------------------------------------- reads

def get_job(conn, job_id: str, *, events: int = 0) -> dict:
    r = conn.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
    if r is None:
        raise AbError("E_NOT_FOUND", f"no such job {job_id}")
    job = _row_to_job(r)
    job["attempts"] = [dict(a) for a in conn.execute(
        "SELECT id,n,state,worker_id,thread_ref,staging_dir,started_at,ended_at,result_json "
        "FROM attempts WHERE job_id=? ORDER BY n", (job_id,))]
    job["artifacts"] = [dict(a) for a in conn.execute(
        "SELECT * FROM artifacts WHERE job_id=? ORDER BY output_rel", (job_id,))]
    if events:
        job["events"] = [dict(e) for e in conn.execute(
            "SELECT seq,ts,kind,data_json FROM job_events WHERE job_id=? ORDER BY seq DESC LIMIT ?",
            (job_id, events))][::-1]
    return job


def list_jobs(conn, state: str | None = None, limit: int = 50, workspace: str | list | None = None) -> list[dict]:
    q, args, where = "SELECT * FROM jobs", [], []
    if state:
        where.append("state=?"); args.append(state)
    if workspace:
        keys = workspace if isinstance(workspace, list) else [str(workspace)]
        where.append(f"workspace IN ({','.join('?' * len(keys))})"); args.extend(keys)
    if where:
        q += " WHERE " + " AND ".join(where)
    q += " ORDER BY created_at DESC, id DESC LIMIT ?"
    args.append(limit)
    return [_row_to_job(r) for r in conn.execute(q, args)]


# ---------------------------------------------------------------- transitions (inside tx)

def _transition(conn, job_id: str, to: str, kind: str, data: dict | None, clock,
                *, error: dict | None = None, allowed_from: set | None = None) -> None:
    cur = conn.execute("SELECT state FROM jobs WHERE id=?", (job_id,)).fetchone()
    if cur is None:
        raise AbError("E_NOT_FOUND", job_id)
    frm = cur["state"]
    if to not in ALLOWED.get(frm, set()) or (allowed_from is not None and frm not in allowed_from):
        raise AbError("E_BAD_TRANSITION", f"{frm} -> {to} not allowed", data={"from": frm, "to": to})
    now = clock()
    conn.execute("UPDATE jobs SET state=?, updated_at=?, error_json=? WHERE id=?",
                 (to, now, json.dumps(error) if error else None, job_id))
    append_event(conn, job_id, kind, {"from": frm, "to": to, **(data or {})}, now)


def transition(conn, job_id, to, kind, data=None, *, clock=time.time, error=None, allowed_from=None):
    with tx(conn):
        _transition(conn, job_id, to, kind, data, clock, error=error, allowed_from=allowed_from)


# ---------------------------------------------------------------- submit

def submit(conn, *, registry: Registry, ws: Workspace, type_: str, spec: dict, outputs: list[str],
           source: dict | None = None, inputs: dict | None = None, allow_versioned: bool = False,
           prefer: list[str] | None = None, link=None, clock=time.time) -> tuple[dict, bool]:
    """Create a job, or return the live/succeeded job for identical work (idempotent).

    `link(conn, job_id)` runs inside the same transaction; if it raises, no job is created."""
    cap_id = registry.capability_for_type(type_)
    cap = registry.route(cap_id, prefer=prefer)
    if not outputs or len(set(outputs)) != len(outputs):
        raise AbError("E_BRIEF_INVALID", "outputs must be a non-empty list of distinct paths")
    if len({Path(o).name for o in outputs}) != len(outputs):
        raise AbError("E_BRIEF_INVALID", "outputs must have distinct file names")
    for o in outputs:
        target = check_output_rel(ws.path, ws.output_roots, o)
        if target.exists() and not allow_versioned:
            raise AbError("E_OUTPUT_EXISTS", f"{o} already exists; it will not be overwritten",
                          hint="resubmit with allow_versioned=true to write -v2, -v3, ...")
    policy = {"allow_versioned": bool(allow_versioned), "allow_overwrite": False}
    job = {"workspace": str(ws.path), "type": type_, "spec": spec, "outputs": list(outputs),
           "inputs": dict(inputs or {}), "source": source, "policy": policy}
    idem = sha256_text(canonical({**job, "capability": cap.id}))
    job_hash = compute_job_hash(job, cap)
    state = "queued" if (not cap.spend_bearing and cap.approval == "auto") else "awaiting_approval"
    max_attempts = 1 if cap.spend_bearing else 2
    now = clock()
    with tx(conn):
        ex = conn.execute(
            f"SELECT id FROM jobs WHERE idempotency_key=? AND state NOT IN {_TERMINAL_SQL}",
            (idem,)).fetchone()
        if ex:
            if link:
                link(conn, ex["id"])
            return get_job(conn, ex["id"]), True
        job_id = new_id("job")
        conn.execute(
            "INSERT INTO jobs(id,schema,idempotency_key,workspace,type,capability,adapter,cost,"
            "source_json,spec_json,outputs_json,inputs_json,policy_json,job_hash,state,attempt,"
            "max_attempts,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (job_id, "job/1", idem, job["workspace"], type_, cap.id, cap.adapter, cap.cost,
             json.dumps(source), canonical(spec), json.dumps(outputs), json.dumps(job["inputs"]),
             json.dumps(policy), job_hash, state, 0, max_attempts, now, now))
        append_event(conn, job_id, "submitted",
                     {"state": state, "capability": cap.id, "adapter": cap.adapter,
                      "cost": cap.cost, "outputs": outputs}, now)
        if link:
            link(conn, job_id)
    return get_job(conn, job_id), False


# ---------------------------------------------------------------- approvals (owner only)

def approve(conn, job_id: str, *, registry: Registry, approved_by: str, ttl_s: float = 86400.0,
            clock=time.time) -> dict:
    """Owner action. Never exposed as an MCP tool."""
    now = clock()
    with tx(conn):
        job = get_job(conn, job_id)
        if job["state"] != "awaiting_approval":
            raise AbError("E_BAD_TRANSITION", f"job is {job['state']}, not awaiting_approval")
        cap = registry.get(job["capability"], job["adapter"])
        if cap is None:
            raise AbError("E_NO_CAPABILITY", "capability no longer registered")
        aid = new_id("apr")
        conn.execute(
            "INSERT INTO approvals(id,job_id,job_hash,capability,adapter,expires_at,created_at,approved_by)"
            " VALUES(?,?,?,?,?,?,?,?)",
            (aid, job_id, compute_job_hash(job, cap), cap.id, cap.adapter, now + ttl_s, now, approved_by))
        append_event(conn, job_id, "approved", {"approval_id": aid, "by": approved_by,
                                                "expires_at": now + ttl_s}, now)
        _transition(conn, job_id, "queued", "queued", {"approval_id": aid}, clock)
    return {"approval_id": aid, "expires_at": now + ttl_s}


def deny(conn, job_id: str, *, by: str, clock=time.time) -> None:
    transition(conn, job_id, "denied", "denied", {"by": by}, clock=clock)


# ---------------------------------------------------------------- claim / lease

def _check_inputs(job: dict) -> dict | None:
    for rel, want in job["inputs"].items():
        try:
            p = safe_read_path(job["workspace"], rel)
            got = sha256_file(p)
        except (AbError, OSError):
            return {"input": rel, "reason": "missing_or_unreadable"}
        if got != want:
            return {"input": rel, "reason": "changed"}
    return None


def claim_next(conn, *, registry: Registry, worker_id: str, lease_s: float = 60.0,
               clock=time.time) -> dict | None:
    """Atomically lease the next dispatchable job. Returns {"job":…, "attempt":…} or None.

    All gates run inside the same IMMEDIATE transaction as the lease insert, so two workers
    can never create the same attempt, and approval expiry is checked at dispatch time.
    """
    now = clock()
    with tx(conn):
        for r in conn.execute("SELECT * FROM jobs WHERE state='queued' ORDER BY created_at, id").fetchall():
            job = _row_to_job(r)
            jid = job["id"]
            cap = registry.get(job["capability"], job["adapter"])
            if cap is None:
                continue
            if job["attempt"] >= job["max_attempts"]:
                _transition(conn, jid, "failed", "retries_exhausted", {}, clock,
                            error=AbError("E_RETRIES_EXHAUSTED").to_dict())
                continue
            changed = _check_inputs(job)
            if changed:
                _transition(conn, jid, "cancelled", "input_changed", changed, clock,
                            error=AbError("E_INPUT_CHANGED", str(changed)).to_dict())
                continue
            active = conn.execute(
                "SELECT COUNT(*) FROM attempts a JOIN jobs j ON j.id=a.job_id "
                "WHERE j.capability=? AND a.state IN ('reserved','started')", (cap.id,)).fetchone()[0]
            if active >= cap.concurrency:
                continue
            approval_id = skey = None
            if cap.spend_bearing:
                ap = conn.execute(
                    "SELECT * FROM approvals WHERE job_id=? AND used_attempt_id IS NULL "
                    "ORDER BY created_at DESC LIMIT 1", (jid,)).fetchone()
                why = None
                if ap is None:
                    why = "approval_missing"
                elif ap["expires_at"] <= now:
                    why = "approval_expired"
                elif ap["job_hash"] != compute_job_hash(job, cap):
                    why = "approval_invalidated"
                if why:
                    _transition(conn, jid, "awaiting_approval", why, {}, clock)
                    continue
                skey = spend_key(job, cap)
                blocked = conn.execute(
                    f"SELECT 1 FROM attempts a JOIN jobs j ON j.id=a.job_id WHERE a.spend_key=? "
                    f"AND a.state IN ('reserved','started','unknown') AND j.state NOT IN {_TERMINAL_SQL} LIMIT 1",
                    (skey,)).fetchone()
                if blocked:
                    continue
                approval_id = ap["id"]
            n = job["attempt"] + 1
            att_id = new_id("att")
            conn.execute(
                "INSERT INTO attempts(id,job_id,n,state,worker_id,lease_expires,heartbeat,spend_key,approval_id)"
                " VALUES(?,?,?,?,?,?,?,?,?)", (att_id, jid, n, "reserved", worker_id, now + lease_s, now,
                                               skey, approval_id))
            if approval_id:
                conn.execute("UPDATE approvals SET used_attempt_id=? WHERE id=?", (att_id, approval_id))
            conn.execute("UPDATE jobs SET attempt=? WHERE id=?", (n, jid))
            _transition(conn, jid, "leased", "leased", {"attempt": n, "attempt_id": att_id,
                                                         "worker": worker_id}, clock)
            return {"job": get_job(conn, jid), "attempt": dict(
                conn.execute("SELECT * FROM attempts WHERE id=?", (att_id,)).fetchone()),
                "capability": cap}
    return None


def start_attempt(conn, attempt_id: str, *, staging_dir: str, clock=time.time) -> None:
    """reserved -> started, committed BEFORE the adapter is spawned (reserve-before-spawn)."""
    now = clock()
    with tx(conn):
        a = conn.execute("SELECT * FROM attempts WHERE id=?", (attempt_id,)).fetchone()
        if a is None or a["state"] != "reserved":
            raise AbError("E_LEASE_LOST", "attempt is no longer reserved")
        conn.execute("UPDATE attempts SET state='started', started_at=?, staging_dir=? WHERE id=?",
                     (now, staging_dir, attempt_id))
        _transition(conn, a["job_id"], "running", "started", {"attempt_id": attempt_id}, clock)


def heartbeat(conn, attempt_id: str, *, lease_s: float, clock=time.time) -> bool:
    now = clock()
    with tx(conn):
        c = conn.execute("UPDATE attempts SET lease_expires=?, heartbeat=? WHERE id=? "
                         "AND state IN ('reserved','started')", (now + lease_s, now, attempt_id))
        return c.rowcount == 1


def set_thread_ref(conn, attempt_id: str, ref: str, *, clock=time.time) -> None:
    with tx(conn):
        a = conn.execute("SELECT job_id FROM attempts WHERE id=?", (attempt_id,)).fetchone()
        conn.execute("UPDATE attempts SET thread_ref=? WHERE id=?", (ref, attempt_id))
        append_event(conn, a["job_id"], "thread_ref", {"attempt_id": attempt_id, "ref": ref}, clock())


def close_attempt(conn, attempt_id: str, state: str, result: dict | None, clock) -> None:
    """Inside tx."""
    conn.execute("UPDATE attempts SET state=?, ended_at=?, result_json=?, lease_expires=NULL WHERE id=?",
                 (state, clock(), json.dumps(result) if result is not None else None, attempt_id))


def reap_expired(conn, *, registry: Registry, clock=time.time) -> list[dict]:
    """Recover from dead workers. Spend-bearing jobs are NEVER requeued automatically."""
    now = clock()
    out = []
    with tx(conn):
        rows = conn.execute("SELECT a.*, j.state AS jstate, j.cost AS jcost, j.attempt AS jattempt, "
                            "j.max_attempts AS jmax FROM attempts a JOIN jobs j ON j.id=a.job_id "
                            "WHERE a.state IN ('reserved','started') AND a.lease_expires < ?", (now,)).fetchall()
        for a in rows:
            jid, spend = a["job_id"], a["jcost"] != "free"
            if a["state"] == "reserved":
                close_attempt(conn, a["id"], "not_started", {"reason": "lease_expired_before_start"}, clock)
                if spend:
                    _transition(conn, jid, "awaiting_approval", "crash_before_start", {"attempt_id": a["id"]}, clock)
                elif a["jattempt"] >= a["jmax"]:
                    _transition(conn, jid, "failed", "retries_exhausted", {}, clock,
                                error=AbError("E_RETRIES_EXHAUSTED").to_dict())
                else:
                    _transition(conn, jid, "queued", "requeued_after_crash", {"attempt_id": a["id"]}, clock)
            else:
                if spend:
                    close_attempt(conn, a["id"], "unknown", {"reason": "lease_expired_after_start"}, clock)
                    _transition(conn, jid, "outcome_unknown", "outcome_unknown",
                                {"attempt_id": a["id"], "reason": "lease_expired_after_start"}, clock)
                else:
                    close_attempt(conn, a["id"], "failed", {"reason": "lease_expired"}, clock)
                    if a["jattempt"] >= a["jmax"]:
                        _transition(conn, jid, "failed", "retries_exhausted", {}, clock,
                                    error=AbError("E_RETRIES_EXHAUSTED").to_dict())
                    else:
                        _transition(conn, jid, "queued", "requeued_after_crash", {"attempt_id": a["id"]}, clock)
            out.append({"job_id": jid, "attempt_id": a["id"], "spend_bearing": spend,
                        "was": a["state"]})
    return out


# ---------------------------------------------------------------- review / cancel

def review(conn, job_id: str, decision: str, note: str = "", *, by: str = "director",
           requeue: bool = False, clock=time.time) -> dict:
    if decision not in ("accept", "reject"):
        raise AbError("E_BAD_REQUEST", "decision must be accept or reject")
    rv = {"decision": decision, "note": note, "by": by, "at": clock()}
    with tx(conn):
        job = get_job(conn, job_id)
        if job["state"] != "awaiting_review":
            raise AbError("E_BAD_TRANSITION", f"job is {job['state']}, not awaiting_review")
        conn.execute("UPDATE jobs SET review_json=? WHERE id=?", (json.dumps(rv), job_id))
        if decision == "accept":
            _transition(conn, job_id, "promoting", "review_accepted", {"note": note}, clock)
        elif requeue and job["attempt"] < job["max_attempts"] and job["cost"] == "free":
            _transition(conn, job_id, "queued", "review_rejected_requeued", {"note": note}, clock)
        elif requeue and job["cost"] != "free":
            # spend-bearing re-run always needs a fresh approval naming the earlier artifact
            conn.execute("UPDATE jobs SET max_attempts=max_attempts+1 WHERE id=?", (job_id,))
            _transition(conn, job_id, "awaiting_approval", "review_rejected_needs_approval", {"note": note}, clock)
        else:
            _transition(conn, job_id, "failed", "review_rejected", {"note": note}, clock,
                        error={"code": "E_REVIEW_REJECTED", "message": note, "retryable": False,
                               "hint": "staged artifacts are retained for inspection", "data": {}})
    return get_job(conn, job_id)


def cancel(conn, job_id: str, *, by: str = "director", clock=time.time) -> dict:
    with tx(conn):
        job = get_job(conn, job_id)
        st = job["state"]
        if st in TERMINAL:
            raise AbError("E_BAD_TRANSITION", f"job already {st}")
        if st in ("leased", "running"):
            conn.execute("UPDATE jobs SET cancel_requested=1, updated_at=? WHERE id=?", (clock(), job_id))
            append_event(conn, job_id, "cancel_requested", {"by": by}, clock())
        elif st == "promoting" and (job["error"] or {}).get("code", "").startswith(("E_PROMOTE", "E_OUTPUT")):
            _transition(conn, job_id, "cancelled", "cancelled", {"by": by}, clock)
        elif st in ("promoting", "outcome_unknown", "validating"):
            raise AbError("E_BAD_TRANSITION", f"cannot cancel a job in {st}; resolve it first")
        else:
            conn.execute("UPDATE attempts SET state='cancelled', ended_at=?, lease_expires=NULL "
                         "WHERE job_id=? AND state IN ('waiting')", (clock(), job_id))
            _transition(conn, job_id, "cancelled", "cancelled", {"by": by}, clock)
    return get_job(conn, job_id)
