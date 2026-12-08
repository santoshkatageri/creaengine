"""`crea`: the owner's control surface. Approvals and recovery live here, not in MCP."""
from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
import threading
from pathlib import Path

from . import briefs, jobs, promote, recovery, service
from .adapters.manual import ManualAdapter
from .errors import AbError
from .registry import Registry
from .store import connect, default_state_dir, verify_chain
from .video import surface as video
from .workspaces import add_workspace, get_workspace


def legacy_main() -> int:
    print("note: `ab` is deprecated; use `crea` (same commands, same state).", file=sys.stderr)
    return main()


def _out(obj) -> None:
    print(json.dumps(obj, indent=2, default=str))


def _need_tty(action: str) -> None:
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise AbError("E_TTY_REQUIRED", f"`ab {action}` needs an interactive terminal",
                      hint="run it yourself in a terminal (an interactive-use guard, not an authorisation boundary)")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="crea")
    p.add_argument("--state-dir", default=None)
    sub = p.add_subparsers(dest="cmd", required=True)
    w = sub.add_parser("workspace"); ws = w.add_subparsers(dest="wcmd", required=True)
    wa = ws.add_parser("add"); wa.add_argument("path")
    wa.add_argument("--output-root", action="append"); wa.add_argument("--brief-dir", action="append")
    wa.add_argument("--settle-s", type=float, default=2.0)
    b = sub.add_parser("build"); b.add_argument("--workspace", required=True); b.add_argument("storyboard")
    for name in ("scan", "submit", "status", "cancel", "doctor", "serve", "worker"):
        sp = sub.add_parser(name)
        if name in ("scan", "submit", "serve"):
            sp.add_argument("--workspace", required=True)
        if name == "submit":
            sp.add_argument("brief"); sp.add_argument("--allow-versioned", action="store_true")
        if name in ("status", "cancel"):
            sp.add_argument("job", nargs="?" if name == "status" else None)
        if name == "worker":
            sp.add_argument("--once", action="store_true"); sp.add_argument("--poll-s", type=float, default=1.0)
    for name in ("approve", "deny", "allow-versioned", "review"):
        sp = sub.add_parser(name); sp.add_argument("job")
        if name == "approve":
            sp.add_argument("--ttl-hours", type=float, default=24.0)
        if name == "review":
            sp.add_argument("decision", choices=["accept", "reject"]); sp.add_argument("--note", default="")
    r = sub.add_parser("recover"); r.add_argument("job"); r.add_argument("--workspace")
    g = r.add_mutually_exclusive_group(); g.add_argument("--adopt"); g.add_argument("--retry", action="store_true")
    g.add_argument("--abandon", action="store_true")
    i = sub.add_parser("inbox", help="everything waiting for you, with the actions for each")
    i.add_argument("--list", action="store_true", help="show it and exit")
    video.add_cli(sub)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    state = Path(args.state_dir) if args.state_dir else default_state_dir()
    db_path = state / "agentbridge.db"
    registry = Registry.load(state / "capabilities.toml")
    conn = connect(db_path)
    try:
        return _dispatch(args, conn, db_path, registry)
    except AbError as e:
        print(f"{e.code}: {e.message}" + (f"\n  hint: {e.hint}" if e.hint else ""), file=sys.stderr)
        return 2


def _dispatch(a, conn, db_path, registry) -> int:
    c = a.cmd
    if c == "workspace":
        _out(add_workspace(conn, a.path, output_roots=tuple(a.output_root or ["assets"]),
                           brief_dirs=tuple(a.brief_dir or ["image-requests"]), settle_s=a.settle_s).__dict__)
    elif c == "scan":
        rows = briefs.scan(get_workspace(conn, a.workspace))
        _out(rows)
    elif c == "submit":
        _out(service.submit_brief(conn, registry, a.workspace, a.brief, allow_versioned=a.allow_versioned))
    elif c == "inbox":
        from . import inbox
        if a.list or not (sys.stdin.isatty() and sys.stdout.isatty()):
            print(inbox.render(inbox.collect(conn, registry)))
        else:
            try:
                inbox.interact(conn, registry, _adapters(state_dir=db_path.parent, registry=registry),
                               by=f"tty:{getpass.getuser()}")
            except (KeyboardInterrupt, EOFError):
                print()
    elif c == "production":
        _out(video.run_cli(a, conn, registry))
    elif c == "build":
        _out(service.submit_storyboard(conn, registry, a.workspace, a.storyboard))
    elif c == "status":
        _out(jobs.get_job(conn, a.job, events=15) if a.job else
             [{"id": j["id"], "state": j["state"], "outputs": j["outputs"]} for j in jobs.list_jobs(conn)])
    elif c == "cancel":
        _out(jobs.cancel(conn, a.job, by="owner"))
    elif c == "review":
        _out(jobs.review(conn, a.job, a.decision, a.note, by="owner"))
    elif c == "approve":
        _need_tty("approve")
        j = jobs.get_job(conn, a.job)
        prior = [x["state"] for x in j["attempts"]]
        print(f"job {j['id']}\n  capability {j['capability']} via {j['adapter']} (cost: {j['cost']})\n"
              f"  outputs {j['outputs']}\n  prior attempts {prior or 'none'}")
        short = j["id"][-6:]
        if input(f"type the last 6 characters of the job id ({short}) to approve: ").strip() != short:
            print("not approved"); return 1
        _out(jobs.approve(conn, a.job, registry=registry, approved_by=f"tty:{getpass.getuser()}",
                          ttl_s=a.ttl_hours * 3600))
    elif c == "deny":
        _need_tty("deny"); jobs.deny(conn, a.job, by=f"tty:{getpass.getuser()}")
    elif c == "allow-versioned":
        _need_tty("allow-versioned"); promote.allow_versioned(conn, a.job, by=f"tty:{getpass.getuser()}")
    elif c == "recover":
        _need_tty("recover")
        j = jobs.get_job(conn, a.job)
        ws = get_workspace(conn, j["workspace"])
        by = f"tty:{getpass.getuser()}"
        adapters = _adapters(state_dir=db_path.parent, registry=registry)
        if a.adopt:
            _out(recovery.adopt(conn, a.job, a.adopt, ws=ws, by=by))
        elif a.retry:
            recovery.retry(conn, a.job, by=by); _out(jobs.get_job(conn, a.job))
        elif a.abandon:
            recovery.abandon(conn, a.job, by=by); _out(jobs.get_job(conn, a.job))
        else:
            _out(recovery.reconcile(conn, a.job, adapters=adapters, ws=ws))
    elif c == "doctor":
        ok, bad = verify_chain(conn)
        counts = {r["state"]: r["n"] for r in conn.execute("SELECT state, COUNT(*) n FROM jobs GROUP BY state")}
        _out({"audit_chain_ok": ok, "first_bad_seq": bad, "jobs_by_state": counts,
              "approvals_without_event": [r["id"] for r in conn.execute(
                  "SELECT id FROM approvals WHERE id NOT IN (SELECT json_extract(data_json,'$.approval_id') "
                  "FROM job_events WHERE kind='approved')")]})
        return 0 if ok else 1
    elif c == "worker":
        from .worker import Worker
        w = Worker(db_path, registry, _adapters(state_dir=db_path.parent, registry=registry), poll_s=a.poll_s)
        if a.once:
            _out({k: v for k, v in w.tick().items()})
        else:
            try:
                w.run_forever(threading.Event())
            except KeyboardInterrupt:
                pass
    elif c == "serve":
        from .server import create_server
        create_server(db_path, a.workspace, registry).run()
    return 0


def _adapters(state_dir: Path, registry: Registry | None = None) -> dict:
    ad = {"manual": ManualAdapter()}
    cap = next((c for c in (registry.all() if registry else []) if c.adapter == "codex-cli"), None)
    if cap is not None:                                  # only when the owner's capabilities.toml names it
        from .adapters.codex import CodexCliAdapter
        o = cap.option_dict
        ad["codex-cli"] = CodexCliAdapter(**{k: o[k] for k in ("binary", "expected_version") if k in o})
    voice = next((c for c in (registry.all() if registry else []) if c.adapter == "edge-tts"), None)
    if voice is not None:
        from .adapters.edge_tts import EdgeTtsAdapter
        o = voice.option_dict
        ad["edge-tts"] = EdgeTtsAdapter(**{k: o[k] for k in ("python", "voice") if k in o})
    flow = next((c for c in (registry.all() if registry else []) if c.adapter == "flow-mcp"), None)
    if flow is not None:
        from .adapters.flow import FlowMcpAdapter
        o = flow.option_dict
        ad["flow-mcp"] = FlowMcpAdapter(command=o["command"], server=o["server"])
    if any(c.adapter == "assemble" for c in (registry.all() if registry else [])):
        from .adapters.assemble import AssembleAdapter
        ad["assemble"] = AssembleAdapter()
    if os.environ.get("AB_ALLOW_FAKE") == "1":          # test harness only
        from .adapters.fake import FakeAdapter
        ad["fake"] = FakeAdapter(state_dir / "fake_store")
    return ad


if __name__ == "__main__":
    sys.exit(main())
