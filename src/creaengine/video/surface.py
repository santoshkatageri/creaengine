"""The production-specific CLI and MCP surface. Approval and recovery stay runtime, owner-only."""
from __future__ import annotations

import getpass

from ..errors import AbError
from . import production


def add_cli(subparsers) -> None:
    p = subparsers.add_parser("production", help="make a Short step by step")
    cmd = p.add_subparsers(dest="pcmd", required=True)
    c = cmd.add_parser("create"); c.add_argument("topic")
    c.add_argument("--workspace", required=True); c.add_argument("--series", required=True)
    s = cmd.add_parser("status"); s.add_argument("production", nargs="?")
    s.add_argument("--workspace"); s.add_argument("--history", action="store_true")
    a = cmd.add_parser("advance"); a.add_argument("production")
    j = cmd.add_parser("adjust", help="change how the final video is put together")
    j.add_argument("production"); j.add_argument("--fit", choices=["contain", "cover", "extend"])
    j.add_argument("--clip", action="append", default=[], metavar="SCENE:TRIM:SPEED")
    j.add_argument("--push", action="append", default=[], metavar="SCENE:ZOOM")
    j.add_argument("--label", action="append", default=[], metavar="SCENE:FROM:Y")
    j.add_argument("--green", action="append", default=[], metavar="SCENE:FIRST WORDS")
    r = cmd.add_parser("resume"); r.add_argument("--workspace", required=True)
    b = cmd.add_parser("rebuild"); b.add_argument("production"); b.add_argument("step", nargs="*")
    b.add_argument("--stale", action="store_true"); b.add_argument("--manual", action="store_true")


def run_cli(a, conn, registry):
    if a.pcmd == "create":
        pid = production.create(conn, a.workspace, a.series, a.topic)
        return production.advance(conn, pid, registry=registry)
    if a.pcmd == "status":
        if a.production:
            production.sync(conn, a.production)
            return production.status(conn, a.production, history=a.history)
        if not a.workspace:
            raise AbError("E_BAD_REQUEST", "give a production id, or --workspace to list them")
        return production.list_productions(conn, a.workspace)
    if a.pcmd == "advance":
        return production.advance(conn, a.production, registry=registry)
    if a.pcmd == "adjust":
        clips = {}
        for item in a.clip:
            try:
                scene, trim, speed = item.split(":")
                clips[scene] = {"trim": float(trim), "speed": float(speed)}
            except ValueError:
                raise AbError("E_BAD_REQUEST", f"--clip wants SCENE:TRIM:SPEED, got {item!r}") from None
        scenes = {}
        try:
            for item in a.push:
                scene, zoom = item.split(":")
                scenes.setdefault(scene, {})["push"] = float(zoom)
            for item in a.label:
                scene, start, y = item.split(":")
                scenes.setdefault(scene, {}).update(label_from=float(start), label_y=float(y))
            for item in a.green:
                scene, words = item.split(":", 1)
                scenes.setdefault(scene, {})["label_green"] = words
        except ValueError:
            raise AbError("E_BAD_REQUEST", "--push wants SCENE:ZOOM, --label wants SCENE:FROM:Y") from None
        return production.adjust(conn, a.production, fit=a.fit, clips=clips, scenes=scenes,
                                 by=f"cli:{getpass.getuser()}")
    if a.pcmd == "resume":
        return production.resume(conn, a.workspace, registry=registry)
    return production.rebuild(conn, a.production, a.step, stale=a.stale, manual=a.manual,
                              by=f"cli:{getpass.getuser()}")


STEP_NAMES = {"image": "picture", "clip": "clip", "assemble": "final video"}


def _title(topic: str, step: str) -> str:
    kind, _, scene = step.partition(":")
    return f"{topic} > {STEP_NAMES.get(kind, kind)}" + (f" ({scene})" if scene else "")


def _productions(conn):
    production.ensure_schema(conn)
    return conn.execute("SELECT id, topic FROM productions ORDER BY created_at, id").fetchall()


def inbox_items(conn, *, clock) -> list:
    """Production steps as inbox items, named by topic and step."""
    from .. import inbox, jobs
    items, waiting = [], {}
    for p in _productions(conn):
        production.sync(conn, p["id"], clock=clock)
        for step in production.status(conn, p["id"])["steps"]:
            state, title = step["state"], _title(p["topic"], step["step"])
            item = None
            if state == "waiting":
                waiting[p["topic"]] = waiting.get(p["topic"], 0) + 1
            elif state == "ready":
                item = inbox.Item("ready", title, ["continue to schedule it"])
            elif state in ("failed", "rejected", "stale"):
                item = inbox.Item("failed", title, [f"reason: {state}: {step['reason']}"],
                                  [("b", "Make a new version")], step["job"])
            elif state == "blocked":
                item = inbox.Item("blocked", title, [f"reason: {step['reason']}", f"next: {step['action']}"],
                                  job_id=step["job"])
            elif state != "accepted" and step["job"]:
                item = inbox.job_item(conn, jobs.get_job(conn, step["job"]), title, clock=clock)
            if item:
                item.production, item.step = p["id"], step["step"]
                items.append(item)
    if waiting:
        items.append(inbox.Item("summary", "", waiting=waiting))
    return items


def inbox_advance(conn, registry, *, clock) -> int:
    """Schedule what has become ready. Creates no approval and spends nothing."""
    return sum(len(production.advance(conn, p["id"], registry=registry, clock=clock)["scheduled"])
               for p in _productions(conn))


def add_mcp(mcp, guard, workspace, registry) -> None:
    @mcp.tool
    @guard
    def create_production(c, series: str, topic: str) -> dict:
        """Start a Short from series/<series>.toml. Grants no approval and spends nothing."""
        pid = production.create(c, workspace, series, topic)
        return production.advance(c, pid, registry=registry, workspace=workspace)

    @mcp.tool
    @guard
    def list_productions(c) -> list[dict]:
        """Productions in this workspace."""
        return production.list_productions(c, workspace)

    @mcp.tool
    @guard
    def get_production(c, id: str, history: bool = False) -> dict:
        """Steps, jobs, accepted files, and what is blocking with the action required."""
        production.status(c, id, workspace=workspace)
        production.sync(c, id)
        return production.status(c, id, history=history, workspace=workspace)

    @mcp.tool
    @guard
    def advance_production(c, id: str) -> dict:
        """Schedule whatever is now eligible (idempotent)."""
        return production.advance(c, id, registry=registry, workspace=workspace)

    @mcp.tool
    @guard
    def resume_productions(c) -> list[dict]:
        """After a restart: advance every unfinished production from its saved state."""
        return production.resume(c, workspace, registry=registry)

    @mcp.tool
    @guard
    def adjust_production_assembly(c, id: str, fit: str | None = None, clips: dict | None = None,
                                   scenes: dict | None = None) -> dict:
        """For the final build only: fit (contain, cover, extend), clips {scene: {trim, speed}},
        scenes {scene: {push, label_y, label_from, label_green}}."""
        return production.adjust(c, id, fit=fit, clips=clips, scenes=scenes, by="director", workspace=workspace)

    @mcp.tool
    @guard
    def rebuild_production_step(c, id: str, steps: list[str] | None = None, stale: bool = False,
                                manual: bool = False) -> dict:
        """Explicitly redo steps (or all stale ones). New paid jobs still need the owner's approval."""
        return production.rebuild(c, id, steps, stale=stale, manual=manual, by="director",
                                  workspace=workspace)
