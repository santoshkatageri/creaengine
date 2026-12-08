"""Workspace path safety.

Outputs: relative, no `..`, inside registered output roots, and NO symlink in any
existing component (a symlink under assets/ could point at shared brand-kit files).
The write itself uses O_NOFOLLOW directory fds so a swap after the check is caught.
Reads (briefs, references): symlinks allowed only if they resolve inside the workspace.
"""
from __future__ import annotations

import errno
import os
from pathlib import Path, PurePosixPath
from typing import Sequence

from .errors import AbError

RESERVED = ".agentbridge"


def _clean_rel(rel: str) -> PurePosixPath:
    if not isinstance(rel, str) or not rel or "\x00" in rel:
        raise AbError("E_PATH_ESCAPE", "empty or invalid path")
    if any(seg in ("", ".", "..") for seg in rel.split("/")):   # PurePosixPath would hide '.' and '//'
        raise AbError("E_PATH_ESCAPE", f"path traversal not allowed: {rel}")
    p = PurePosixPath(rel)
    if p.is_absolute() or rel.startswith(("~", "\\")):
        raise AbError("E_PATH_ESCAPE", f"absolute path not allowed: {rel}")
    parts = p.parts
    if any(part in ("..", ".", "") for part in parts) or not parts:
        raise AbError("E_PATH_ESCAPE", f"path traversal not allowed: {rel}")
    if parts[0] == RESERVED:
        raise AbError("E_PATH_ESCAPE", "reserved directory")
    return p


def workspace_real(workspace: str | Path) -> Path:
    try:
        return Path(workspace).resolve(strict=True)
    except OSError as e:
        raise AbError("E_PATH_ESCAPE", f"workspace not found: {workspace}") from e


def _under_roots(p: PurePosixPath, roots: Sequence[str]) -> bool:
    return any(p.is_relative_to(PurePosixPath(r)) and p != PurePosixPath(r) for r in roots)


def check_output_rel(workspace: str | Path, roots: Sequence[str], rel: str) -> Path:
    """Validate an output path without touching it; returns the absolute target."""
    p = _clean_rel(rel)
    if not _under_roots(p, roots):
        raise AbError("E_PATH_ESCAPE", f"{rel} is outside output roots {list(roots)}")
    ws = workspace_real(workspace)
    cur = ws
    for part in p.parts:
        cur = cur / part
        if os.path.islink(cur):
            raise AbError("E_PATH_ESCAPE", f"symlink in output path: {cur.relative_to(ws)}")
    if cur.exists() and not cur.is_file():
        raise AbError("E_PATH_ESCAPE", "output path exists and is not a regular file")
    real_parent = Path(os.path.realpath(cur.parent))
    if not (real_parent == ws or ws in real_parent.parents):
        raise AbError("E_PATH_ESCAPE", "output parent resolves outside workspace")
    return cur


def safe_read_path(workspace: str | Path, rel: str) -> Path:
    p = _clean_rel(rel)
    ws = workspace_real(workspace)
    target = (ws / p).resolve(strict=False)
    if not (target == ws or ws in target.parents):
        raise AbError("E_PATH_ESCAPE", f"{rel} resolves outside the workspace")
    return target


def open_output_dir(workspace: str | Path, roots: Sequence[str], rel: str,
                    *, create: bool) -> tuple[int, str]:
    """Return (dir_fd, basename). Every directory is opened with O_NOFOLLOW; caller closes."""
    p = _clean_rel(rel)
    if not _under_roots(p, roots):
        raise AbError("E_PATH_ESCAPE", f"{rel} is outside output roots {list(roots)}")
    ws = workspace_real(workspace)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(ws, os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in p.parts[:-1]:
            try:
                nfd = os.open(part, flags, dir_fd=fd)
            except FileNotFoundError:
                if not create:
                    raise
                try:
                    os.mkdir(part, 0o755, dir_fd=fd)
                except FileExistsError:
                    pass
                nfd = os.open(part, flags, dir_fd=fd)
            except OSError as e:
                if e.errno in (errno.ELOOP, errno.ENOTDIR, errno.EMLINK):
                    raise AbError("E_PATH_ESCAPE", f"symlink or non-directory at {part}") from e
                raise
            os.close(fd)
            fd = nfd
        return fd, p.parts[-1]
    except BaseException:
        os.close(fd)
        raise
