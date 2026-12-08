"""Owner-registered workspaces. Config lives in the state DB, not in the workspace,
so a harness running inside the workspace cannot widen its own output roots."""
from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path

from .errors import AbError
from .paths import workspace_real
from .store import crea_command, tx


@dataclass(frozen=True)
class Workspace:
    path: Path
    output_roots: tuple
    brief_dirs: tuple
    max_artifact_bytes: int = 50 * 1024 * 1024
    settle_s: float = 2.0


def add_workspace(conn, path, *, output_roots=("assets",), brief_dirs=("image-requests",),
                  max_artifact_bytes=50 * 1024 * 1024, settle_s=2.0, clock=time.time) -> Workspace:
    ws = workspace_real(path)
    with tx(conn):
        conn.execute(
            "INSERT OR REPLACE INTO workspaces VALUES(?,?,?,?,?,?)",
            (str(ws), json.dumps(list(output_roots)), json.dumps(list(brief_dirs)),
             max_artifact_bytes, settle_s, clock()))
    return get_workspace(conn, ws)


def workspace_keys(conn, ws: Path) -> list[str]:
    """Strings under which `ws` (a resolved directory) may be stored: itself, plus former paths the
    owner lists in <state dir>/workspace-moves.json as {old: new}. An old path counts only while it
    still resolves to that same directory (a symlink), so records are reused, never rewritten."""
    keys = [str(ws)]
    db = conn.execute("PRAGMA database_list").fetchone()[2]
    moves = Path(db).parent / "workspace-moves.json"
    if db and moves.is_file():
        keys += [old for old, new in json.loads(moves.read_text()).items()
                 if new == str(ws) and Path(old).resolve() == ws]
    return keys


def get_workspace(conn, path) -> Workspace:
    ws = workspace_real(path)
    r = None
    for key in workspace_keys(conn, ws):
        r = r or conn.execute("SELECT * FROM workspaces WHERE path=?", (key,)).fetchone()
    if r is None:
        raise AbError("E_WORKSPACE_UNREGISTERED", f"{ws} is not a registered workspace",
                      hint=f"owner must run: {crea_command(conn, 'workspace', 'add', str(ws))}")
    return Workspace(ws, tuple(json.loads(r["output_roots"])),
                     tuple(json.loads(r["brief_dirs"])), r["max_artifact_bytes"], r["settle_s"])
