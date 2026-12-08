"""`crea inbox`: everything waiting on the owner, with the actions that apply to each.

Approving execution (permission to run once) and accepting output (keep the result) are separate
actions on separate items. Listing never decides anything; only `interact` acts, and the CLI offers
it only in a terminal.
"""
from __future__ import annotations

import json
import shlex
import time
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

from . import jobs, promote, recovery
from .adapters.manual import poll_inbox
from .errors import AbError
from .worker import Worker
from .workspaces import get_workspace

SECTIONS = [("approval", "Needs approval"), ("review", "Needs review"), ("manual", "Needs your files"),
            ("recovery", "Needs recovery"), ("failed", "Blocked or failed"), ("blocked", "Blocked or failed"),
            ("interrupted", "Interrupted"), ("executing", "Executing now"), ("finishing", "Being checked or saved"),
            ("queued", "Queued, not started"), ("ready", "Ready to schedule")]
TEXT = (".txt", ".md", ".json", ".srt")


@dataclass
class Item:
    kind: str
    title: str
    lines: list[str] = field(default_factory=list)
    actions: list[tuple[str, str]] = field(default_factory=list)
    job_id: str | None = None
    production: str | None = None
    step: str | None = None
    open_path: str | None = None
    waiting: dict = field(default_factory=dict)          # only on the summary entry


def clean(text: str) -> str:
    """Drop control characters: file contents and tool messages must not drive the terminal."""
    return "".join(c for c in str(text) if c == "\n" or c == "\t" or unicodedata.category(c)[0] != "C")


def _usage(job: dict) -> str:
    spec = job["spec"]
    if job["adapter"] == "flow-mcp" and job["capability"] == "image.generate":
        return "one Flow picture (Nano Banana), capped at 0 credits: if Flow asks a price, nothing is made"
    if job["adapter"] == "flow-mcp":
        return (f"up to {spec.get('max_credits')} Flow credits for one {spec.get('duration', '?')} s clip, "
                f"one attempt")
    if job["adapter"] == "codex-cli":
        return "one Codex run on your subscription (it does not report how much allowance an image uses)"
    return f"{job['cost']} usage, one run"


def _preview(job: dict) -> tuple[list[str], str | None]:
    lines, first = [], None
    for a in job["artifacts"]:
        path = Path(a["staged_path"] or "")
        first = first or str(path)
        facts = json.loads(a["validation_json"] or "{}").get("facts", {})
        about = [f"{a['width']}x{a['height']}" if a["width"] else "",
                 f"{float(facts['duration']):.1f} s" if facts.get("duration") else "",
                 f"{max(1, round((a['bytes'] or 0) / 1024))} KB"]
        lines.append(f"{path.name}  ({', '.join(x for x in about if x)})")
        lines.append(f"  {path}")
        if path.suffix.lower() in TEXT and path.is_file() and not path.is_symlink():
            body = path.read_text(errors="replace")[:1500].splitlines()
            lines += [f"  | {line}" for line in body[:14]] + (["  | ..."] if len(body) > 14 else [])
    return lines, first


def job_item(conn, job: dict, title: str, *, clock=time.time) -> Item | None:
    """How one runtime job appears, or None when it needs nothing and is doing nothing."""
    state, jid, error = job["state"], job["id"], job["error"] or {}
    item = Item("", title, job_id=jid)
    outputs = [f"will make: {o}" for o in job["outputs"]]
    if state == "awaiting_approval":
        item.kind = "approval"
        item.lines = [f"tool: {job['adapter']} ({job['capability']})", f"usage: {_usage(job)}", *outputs,
                      f"earlier attempts: {', '.join(a['state'] for a in job['attempts']) or 'none'}"]
        if job["spec"].get("prompt"):
            item.lines.append(f"request: {job['spec']['prompt'][:400]}")
        item.actions = [("e", "Approve execution (permits one run within 24 hours)"), ("n", "Deny")]
    elif state == "awaiting_review":
        item.kind = "review"
        item.lines, item.open_path = _preview(job)
        item.actions = [("k", "Accept output (keep it)"), ("x", "Reject output"), ("o", "Open the file")]
    elif state == "needs_manual":
        ws = get_workspace(conn, job["workspace"])
        folder = ws.path / ".agentbridge" / "inbox" / jid
        found = poll_inbox(job, ws.path, settle_s=ws.settle_s, now=clock())
        item.kind = "manual"
        names = [Path(o).name for o in job["outputs"]]
        missing = found["detail"] if found.get("reason") == "missing" else names
        item.lines = [f"missing: {', '.join(missing)}", f"put it in: {folder}",
                      f"instructions: {ws.path / '.agentbridge' / 'outbox' / (jid + '.md')}"]
        if found["status"] == "unresolved":
            item.lines.insert(0, f"problem: {found['reason']} {found.get('detail')}")
        elif found["status"] in ("ready",) or found.get("reason") == "settling":
            item.lines[0] = "the file is there; continue to check it"
        if job["capability"] == "content.write" and found.get("reason") == "missing":
            item.lines.append("no tool writes this one: write it yourself, or ask your assistant to draft it there")
        item.open_path, item.actions = str(folder), [("o", "Open the folder")]
    elif state == "outcome_unknown":
        item.kind = "recovery"
        last = json.loads(job["attempts"][-1]["result_json"] or "{}") if job["attempts"] else {}
        item.lines = [f"It is unknown whether {job['adapter']} ran or charged you. Nothing is retried by itself.",
                      f"what happened: {last.get('reason', '')} {last.get('message', '')}".rstrip(), *outputs]
        if job["adapter"] == "flow-mcp":
            made = "picture" if job["capability"] == "image.generate" else "video"
            item.lines.append(f"check Google Flow first: if the {made} named {jid}-scene-01 is finished, "
                              f"download it and attach it")
        item.actions = [("f", "Look for the finished result (spends nothing)"),
                        ("a", "Attach a result you downloaded (spends nothing)"),
                        ("r", "Run again (may charge twice; needs a new approval)"), ("d", "Give up on this job")]
    elif state in ("leased", "running"):
        alive = conn.execute("SELECT 1 FROM attempts WHERE job_id=? AND state IN ('reserved','started') "
                             "AND lease_expires>=?", (jid, clock())).fetchone()
        item.kind = "executing" if alive else "interrupted"
        item.lines = [f"tool: {job['adapter']}"] if alive else \
            ["the worker running this stopped responding; continue to settle it"]
    elif state == "validating":
        item.kind, item.lines = "finishing", ["output is waiting to be checked"]
    elif state == "promoting":
        if error.get("code"):
            item.kind = "blocked"
            item.lines = [f"reason: {error.get('message')}", f"next: {error.get('hint') or 'restore the file'}"]
        else:
            item.kind, item.lines = "finishing", ["accepted output is waiting to be saved"]
    elif state == "queued":
        item.kind = "queued"
        approved = job["cost"] != "free"
        item.lines = [f"tool: {job['adapter']}" + (f"; approved, will use {_usage(job)}" if approved else "")]
    elif state == "failed":
        item.kind, item.lines = "failed", [f"reason: {error.get('message') or 'job failed'}"]
    else:
        return None
    return item


def collect(conn, registry, *, clock=time.time) -> list[Item]:
    from .video import surface                              # the video layer names its own work
    items = surface.inbox_items(conn, clock=clock)
    recent = clock() - 86400
    for job in reversed(jobs.list_jobs(conn, limit=500)):
        if (job["source"] or {}).get("kind") == "production":
            continue
        if job["state"] == "failed" and job["updated_at"] < recent:
            continue                                        # old standalone failures: `crea status`
        if job["state"] == "failed" and (job["error"] or {}).get("code") == "E_ABANDONED":
            continue                                        # the owner already gave up on it
        item = job_item(conn, jobs.get_job(conn, job["id"]), f"{Path(job['outputs'][0]).name} (single job)", clock=clock)
        if item:
            items.append(item)
    order = [k for k, _ in SECTIONS]
    return sorted(items, key=lambda i: order.index(i.kind) if i.kind in order else len(order))


def render(items: list[Item]) -> str:
    names = dict(SECTIONS)
    out, heading, n = [], None, 0
    for item in items:
        if item.kind == "summary":
            continue
        n += 1
        if names[item.kind] != heading:
            heading = names[item.kind]
            out.append(f"\n{heading}")
        out.append(f"  {n}. {item.title}")
        reason = next((line for line in item.lines if line.startswith(("reason:", "missing:", "usage:"))), None)
        if reason:
            out.append(f"       {reason}")
    if not n:
        out.append("Nothing is waiting for you.")
    for item in items:
        if item.kind == "summary":
            out.append("\n" + "\n".join(f"{topic}: {count} step(s) waiting on earlier steps"
                                        for topic, count in item.waiting.items()))
    return clean("\n".join(out).strip("\n"))


# ---------------------------------------------------------------- actions

def _continue(conn, registry, adapters, say, clock) -> bool:
    """Schedule ready steps and run what is queued. Spends only what was approved."""
    from .video import surface
    db = conn.execute("PRAGMA database_list").fetchone()[2]
    worker = Worker(db, registry, adapters, clock=clock)
    ran = False
    try:
        for _ in range(50):
            added = surface.inbox_advance(conn, registry, clock=clock)
            queued = jobs.list_jobs(conn, "queued", 100)
            if queued:
                say(clean(f"working: {', '.join(Path(j['outputs'][0]).name for j in queued)} "
                          f"(leave this window open)"))
            if not worker.tick()["activity"] and not added:
                break
            ran = True
        return ran
    finally:
        worker.conn.close()


def _run(conn, items, registry, adapters, say, clock) -> None:
    """`c`, from the list or from an item; says so when only the owner can move things on."""
    ran = _continue(conn, registry, adapters, say, clock)
    if not ran:
        say("Nothing to run. Open an item by its number to act on it.")


def _act(conn, item: Item, key: str, registry, adapters, by: str, ask, say, opener, clock) -> None:
    jid = item.job_id
    if key == "e":
        jobs.approve(conn, jid, registry=registry, approved_by=by, clock=clock)
        say("Approved for one run. Press c to run it.")
    elif key == "n":
        jobs.deny(conn, jid, by=by, clock=clock)
    elif key in ("k", "x"):
        if key == "x" and ask("type reject to confirm (anything else keeps it waiting): ").strip() != "reject":
            say("Not rejected.")
            return
        note = "" if key == "k" else ask("why reject it? ").strip()
        job = jobs.review(conn, jid, "accept" if key == "k" else "reject", note, by="owner", clock=clock)
        if key == "k":
            res = promote.promote_job(conn, jid, ws=get_workspace(conn, job["workspace"]), clock=clock)
            say("Accepted and saved." if res["status"] == "succeeded" else
                clean(f"Accepted, but saving is blocked: {res['error']['message']}"))
        else:
            say("Rejected. The staged files are kept.")
    elif key == "o":
        opener(item.open_path)
    elif key == "f":
        ws = get_workspace(conn, jobs.get_job(conn, jid)["workspace"])
        say(clean(str(recovery.reconcile(conn, jid, adapters=adapters, ws=ws, clock=clock))))
    elif key == "a":
        typed = ask("drag the file here, then press Enter: ").strip()
        parts = shlex.split(typed) if typed else []
        path = Path(parts[0]).expanduser() if len(parts) == 1 else Path(typed).expanduser()
        if not typed or not path.is_file():
            say("No file there; nothing changed.")
            return
        ws = get_workspace(conn, jobs.get_job(conn, jid)["workspace"])
        res = recovery.adopt(conn, jid, path, ws=ws, by=by, clock=clock)
        say("Attached. Press c to check it." if res["status"] == "staged" else clean(f"Not attached: {res}"))
    elif key == "r":
        if ask("this may charge you twice. type retry to confirm: ").strip() == "retry":
            recovery.retry(conn, jid, by=by, clock=clock)
        else:
            say("not retried")
    elif key == "d":
        if ask("type abandon to give up on this job: ").strip() == "abandon":
            recovery.abandon(conn, jid, by=by, clock=clock)
    elif key == "b":
        from .video import production
        production.rebuild(conn, item.production, [item.step], by=by, clock=clock)
        say("A new version will be scheduled when you press c.")


def interact(conn, registry, adapters, *, by: str, ask=input, say=print, opener=None, clock=time.time) -> None:
    opener = opener or _open
    while True:
        items = collect(conn, registry, clock=clock)
        say("\n" + render(items))
        choice = ask("\nnumber to open, c to continue, q to quit: ").strip().lower()
        if choice == "q":
            return
        try:
            if choice == "c":
                _run(conn, items, registry, adapters, say, clock)
                continue
            numbered = [i for i in items if i.kind != "summary"]
            if not (choice.isdigit() and 0 < int(choice) <= len(numbered)):
                continue
            item = numbered[int(choice) - 1]
            say(clean("\n".join([f"\n{item.title}", *[f"  {line}" for line in item.lines],
                                 *[f"  [{k}] {label}" for k, label in item.actions]])))
            key = ask("action (Enter to go back): ").strip().lower()
            if key == "c":
                _run(conn, items, registry, adapters, say, clock)
            elif key in dict(item.actions):
                _act(conn, item, key, registry, adapters, by, ask, say, opener, clock)
        except AbError as e:
            say(clean(f"{e.code}: {e.message}"))


def _open(path: str) -> None:
    import subprocess
    import sys
    if sys.platform == "darwin" and path and Path(path).exists():
        # reveal media and text with their default viewer; never execute anything
        subprocess.run(["open", path], check=False)
    else:
        print(path)
