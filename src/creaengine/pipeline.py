"""Staging and validation: candidate files -> staged copies -> validated -> awaiting_review.

Nothing here writes to a final output path (see promote.py)."""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import time
from pathlib import Path

from .errors import AbError
from .jobs import _transition, close_attempt, get_job, new_id, sha256_file
from .store import append_event, tx
from .validation import Validator, default_validator
from .workspaces import Workspace


def ensure_staging(ws_path: Path, job_id: str, n: int) -> Path:
    cur = Path(ws_path).resolve(strict=True)
    for part in (".agentbridge", "staging", job_id, str(n)):
        cur = cur / part
        if cur.is_symlink():
            raise AbError("E_PATH_ESCAPE", f"symlink in staging path: {cur}")
        cur.mkdir(exist_ok=True)
    gi = Path(ws_path).resolve() / ".agentbridge" / ".gitignore"
    if not gi.exists():
        gi.write_text("*\n")
    return cur


def _copy_into_staging(src: Path, sdir: Path, name: str) -> Path:
    """Exclusive, no-follow create of `name` inside the staging dir (via a dir fd).

    A pre-planted symlink (live or dangling) at the destination, or a symlinked staging dir,
    can never redirect the write: O_EXCL|O_NOFOLLOW fails instead of following it."""
    try:
        dir_fd = os.open(sdir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as e:
        raise AbError("E_PATH_ESCAPE", f"staging dir is not a plain directory: {sdir}") from e
    try:
        src_fd = os.open(src, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as e:
        os.close(dir_fd)
        raise AbError("E_PATH_ESCAPE", f"cannot open candidate without following links: {src}") from e
    try:
        try:
            dst_fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=dir_fd)
        except FileExistsError:
            st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            if not stat.S_ISREG(st.st_mode):
                raise AbError("E_PATH_ESCAPE", f"{name} in staging is not a regular file (symlink?)")
            sst = os.fstat(src_fd)
            if (st.st_dev, st.st_ino) == (sst.st_dev, sst.st_ino):
                return sdir / name                    # the adapter already wrote it here
            h = hashlib.sha256(); h2 = hashlib.sha256()
            with os.fdopen(os.dup(src_fd), "rb") as a:
                for c in iter(lambda: a.read(1 << 20), b""):
                    h.update(c)
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dir_fd)
            with os.fdopen(fd, "rb") as b:
                for c in iter(lambda: b.read(1 << 20), b""):
                    h2.update(c)
            if h.digest() != h2.digest():
                raise AbError("E_STAGING_CONFLICT", f"{name} already staged with different content")
            return sdir / name                        # identical re-stage after a crash
        with os.fdopen(dst_fd, "wb") as dst, os.fdopen(src_fd, "rb", closefd=False) as srcf:
            shutil.copyfileobj(srcf, dst)
            dst.flush()
            os.fsync(dst.fileno())
        return sdir / name
    finally:
        os.close(src_fd)
        os.close(dir_fd)


def match_candidates(job: dict, files: list[Path], *, allow_rename: bool) -> tuple[dict | None, dict | None]:
    """Strict one-to-one mapping output -> candidate. Returns (mapping, unresolved)."""
    outs = {Path(o).name: o for o in job["outputs"]}
    by_name = {}
    for f in files:
        by_name.setdefault(f.name, []).append(f)
    if any(len(v) > 1 for v in by_name.values()):
        return None, {"status": "unresolved", "reason": "multiple_candidates",
                      "candidates": [str(f) for f in files]}
    if allow_rename and len(outs) == 1 and len(files) == 1:
        return {next(iter(outs.values())): files[0]}, None
    names = set(by_name)
    if names != set(outs):
        reason = "no_candidates" if not files else (
            "multiple_candidates" if len(files) > len(outs) else "name_mismatch")
        return None, {"status": "unresolved", "reason": reason, "expected": sorted(outs),
                      "candidates": [str(f) for f in files]}
    return {outs[n]: by_name[n][0] for n in names}, None


def stage_candidates(conn, job_id: str, attempt_id: str, files: list[Path], ws: Workspace,
                     *, allow_rename: bool, clock=time.time) -> dict:
    """Copy (never move) candidates into per-attempt staging, record them, -> validating."""
    job = get_job(conn, job_id)
    mapping, unresolved = match_candidates(job, [Path(f) for f in files], allow_rename=allow_rename)
    if unresolved:
        return unresolved
    for src in mapping.values():
        if src.is_symlink() or not src.is_file():
            return {"status": "unresolved", "reason": "unreadable", "candidates": [str(src)]}
    n = conn.execute("SELECT n FROM attempts WHERE id=?", (attempt_id,)).fetchone()["n"]
    try:
        sdir = ensure_staging(ws.path, job_id, n)
    except AbError as e:
        return {"status": "unresolved", "reason": "unreadable", "detail": f"{e.code}: {e.message}"}
    staged = []
    try:
        for out_rel, src in sorted(mapping.items()):
            dest = _copy_into_staging(src, sdir, Path(out_rel).name)
            staged.append((out_rel, dest, sha256_file(dest)))
    except AbError as e:
        return {"status": "unresolved", "reason": "unreadable", "detail": f"{e.code}: {e.message}"}
    except OSError as e:
        return {"status": "unresolved", "reason": "unreadable", "detail": str(e)}
    with tx(conn):
        conn.execute("UPDATE artifacts SET state='superseded' WHERE job_id=? AND state='staged'", (job_id,))
        for out_rel, dest, sha in staged:
            conn.execute(
                "INSERT INTO artifacts(id,job_id,attempt_id,output_rel,staged_path,sha256,bytes,state)"
                " VALUES(?,?,?,?,?,?,?,'staged')",
                (new_id("art"), job_id, attempt_id, out_rel, str(dest), sha, dest.stat().st_size))
        close_attempt(conn, attempt_id, "finished", {"staged": [str(d) for _, d, _ in staged]}, clock)
        _transition(conn, job_id, "validating", "candidates_staged",
                    {"attempt_id": attempt_id, "files": [Path(o).name for o, _, _ in staged]}, clock)
    return {"status": "staged", "staged": [str(d) for _, d, _ in staged]}


def run_validation(conn, job_id: str, ws: Workspace, *, validator: Validator | None = None,
                   clock=time.time) -> dict:
    """Idempotent: safe to re-run for a job left in `validating` by a crash."""
    job = get_job(conn, job_id)
    if job["state"] != "validating":
        raise AbError("E_BAD_TRANSITION", f"job is {job['state']}, not validating")
    validator = validator or default_validator()
    results, ok = [], True
    for art in [a for a in job["artifacts"] if a["state"] == "staged"]:
        v = validator(Path(art["staged_path"]), job=job, output_rel=art["output_rel"],
                      max_bytes=ws.max_artifact_bytes)
        ok &= v.ok
        results.append((art["id"], v))
    with tx(conn):
        for art_id, v in results:
            f = v.facts
            conn.execute("UPDATE artifacts SET validation_json=?, mime=?, width=?, height=?, has_alpha=? WHERE id=?",
                         (json.dumps(v.to_dict()), f.get("mime"), f.get("width"), f.get("height"),
                          None if f.get("has_alpha") is None else int(f["has_alpha"]), art_id))
        if ok and results:
            _transition(conn, job_id, "awaiting_review", "validated", {"artifacts": len(results)}, clock)
        else:
            fails = [{"artifact": a, **x} for a, v in results for x in v.failures]
            _transition(conn, job_id, "failed", "validation_failed", {"failures": fails}, clock,
                        error=AbError("E_VALIDATION_FAILED", "mechanical validation failed",
                                      hint="staged artifacts retained for inspection",
                                      data={"failures": fails}).to_dict())
    return get_job(conn, job_id)
