"""Staged artifact promotion: exclusive create only, never overwrite, crash-reconcilable.

Sequence per artifact (each step is safe to repeat after a crash):
  intent(db) -> link (exclusive) -> fsync -> verify sha -> record(db) -> unlink staged.
`promote_job` is idempotent: running it again after ANY crash point completes or reports the
state; it never replaces an existing file with different content.
"""
from __future__ import annotations

import errno
import json
import os
import shutil
import time
from pathlib import Path
from typing import Callable

from .errors import AbError
from .jobs import _transition, get_job, sha256_file
from .paths import open_output_dir
from .store import append_event, crea_command, tx
from .workspaces import Workspace

_link = os.link          # monkeypatched in tests to simulate cross-device (EXDEV)
Hook = Callable[[str], None]
MAX_VERSION = 99


def _versioned(rel: str, n: int) -> str:
    p = Path(rel)
    return str(p.with_name(f"{p.stem}-v{n}{p.suffix}"))


def _candidates(rel: str, allow_versioned: bool):
    yield rel
    if allow_versioned:
        for n in range(2, MAX_VERSION + 1):
            yield _versioned(rel, n)


def _sha_at(dir_fd: int, name: str) -> str | None:
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    except OSError as e:
        if e.errno in (errno.ELOOP, errno.EMLINK):
            raise AbError("E_PATH_ESCAPE", f"{name} is a symlink") from e
        raise
    import hashlib
    h = hashlib.sha256()
    try:
        while chunk := os.read(fd, 1 << 20):
            h.update(chunk)
    finally:
        os.close(fd)
    return h.hexdigest()


def _fsync_name(dir_fd: int, name: str) -> None:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dir_fd)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)
    os.fsync(dir_fd)


def _cleanup_tmp(dir_fd: int, job_id: str) -> None:
    prefix = f".ab-tmp-{job_id}-"
    for entry in os.listdir(dir_fd):
        if entry.startswith(prefix):
            try:
                os.unlink(entry, dir_fd=dir_fd)
            except FileNotFoundError:
                pass


def _link_exclusive(staged: Path, dir_fd: int, name: str, job_id: str) -> None:
    """Create `name` in dir_fd as a hard link of `staged`; FileExistsError if present."""
    try:
        _link(staged, name, dst_dir_fd=dir_fd)
        return
    except OSError as e:
        if e.errno != errno.EXDEV:
            raise
    # cross-device: copy to an O_EXCL temp name inside the target dir, then link (still exclusive)
    tmp = f".ab-tmp-{job_id}-{os.getpid()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644, dir_fd=dir_fd)
    try:
        with open(staged, "rb") as src, os.fdopen(fd, "wb") as dst:
            shutil.copyfileobj(src, dst)
            dst.flush()
            os.fsync(dst.fileno())
        os.link(tmp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    finally:
        try:
            os.unlink(tmp, dir_fd=dir_fd)
        except FileNotFoundError:
            pass


def _record_intent(conn, art_id: str, job_id: str, final_rel: str, sha: str, clock) -> None:
    with tx(conn):
        conn.execute("UPDATE artifacts SET final_path=? WHERE id=?", (final_rel, art_id))
        append_event(conn, job_id, "promote_intent", {"artifact": art_id, "final": final_rel, "sha256": sha}, clock())


def _promote_one(conn, job: dict, art: dict, ws: Workspace, clock, hook: Hook) -> dict:
    staged = Path(art["staged_path"])
    want = art["sha256"]
    allow_v = bool(job["policy"].get("allow_versioned"))
    staged_exists = staged.exists()
    if staged_exists and sha256_file(staged) != want:
        raise AbError("E_PROMOTE_HASH_MISMATCH", "staged file changed after validation",
                      data={"artifact": art["id"]})
    last_conflict = None
    # a recorded intent means an earlier run may have already linked this name: try it first
    start_rel = art["final_path"] or art["output_rel"]
    cands = list(_candidates(art["output_rel"], allow_v))
    if start_rel in cands:
        cands = cands[cands.index(start_rel):]
    for rel in cands:
        dir_fd, name = open_output_dir(ws.path, ws.output_roots, rel, create=True)
        try:
            _cleanup_tmp(dir_fd, job["id"])
            existing = _sha_at(dir_fd, name)
            if existing is None and not staged_exists:
                raise AbError("E_PROMOTE_LOST", "staged file and final file are both missing",
                              data={"artifact": art["id"], "final": rel})
            if existing is not None and existing != want:
                last_conflict = rel
                if allow_v:
                    continue
                raise AbError("E_OUTPUT_EXISTS", f"{rel} exists with different content; not overwritten",
                              hint=f"owner: `{crea_command(conn, 'allow-versioned', job['id'])}` or "
                                   f"`{crea_command(conn, 'cancel', job['id'])}`",
                              data={"final": rel})
            if existing is None:
                _record_intent(conn, art["id"], job["id"], rel, want, clock)
                hook("before_link")
                try:
                    _link_exclusive(staged, dir_fd, name, job["id"])
                except FileExistsError:       # lost a race: re-evaluate this name
                    now_sha = _sha_at(dir_fd, name)
                    if now_sha != want:
                        last_conflict = rel
                        if allow_v:
                            continue
                        raise AbError("E_OUTPUT_EXISTS", f"{rel} appeared with different content",
                                      data={"final": rel})
                hook("after_link")
                _fsync_name(dir_fd, name)
                hook("after_fsync")
            else:
                _record_intent(conn, art["id"], job["id"], rel, want, clock)   # adopt crash survivor
            if _sha_at(dir_fd, name) != want:
                raise AbError("E_PROMOTE_HASH_MISMATCH", "final file hash differs after link",
                              data={"final": rel})
            with tx(conn):
                conn.execute("UPDATE artifacts SET state='promoted', final_path=? WHERE id=?", (rel, art["id"]))
                append_event(conn, job["id"], "artifact_promoted",
                             {"artifact": art["id"], "final": rel, "sha256": want}, clock())
            hook("after_record")
            if staged.exists():
                staged.unlink()
            hook("after_unlink_staged")
            return {"artifact": art["id"], "final": rel}
        finally:
            os.close(dir_fd)
    raise AbError("E_OUTPUT_EXISTS", f"no free versioned name for {art['output_rel']}",
                  data={"last": last_conflict})


def _verify_recorded(conn, job: dict, art: dict, ws: Workspace, clock) -> None:
    """An artifact the DB calls `promoted` must really be at its final path, byte-identical.

    Only then may the staged copy be deleted. If the final copy vanished while staging survives,
    the record is reverted to `staged` so it is promoted again; if neither survives, or the final
    path now holds different content, promotion is blocked and nothing is deleted."""
    want, rel = art["sha256"], art["final_path"]
    staged = Path(art["staged_path"] or "")
    try:
        dir_fd, name = open_output_dir(ws.path, ws.output_roots, rel, create=False)
    except FileNotFoundError:
        dir_fd, name = None, None
    try:
        existing = _sha_at(dir_fd, name) if dir_fd is not None else None
    finally:
        if dir_fd is not None:
            os.close(dir_fd)
    if existing == want:
        if art["staged_path"] and staged.exists():
            staged.unlink()
        return
    if existing is not None:
        raise AbError("E_PROMOTE_HASH_MISMATCH", f"{rel} differs from the promoted artifact; staging kept",
                      data={"final": rel, "artifact": art["id"]})
    if art["staged_path"] and staged.exists() and sha256_file(staged) == want:
        with tx(conn):
            conn.execute("UPDATE artifacts SET state='staged' WHERE id=?", (art["id"],))
            append_event(conn, job["id"], "promoted_final_missing",
                         {"artifact": art["id"], "final": rel, "action": "re-promote from staging"}, clock())
        return
    raise AbError("E_PROMOTE_LOST", "recorded as promoted but neither the final nor the staged copy survives",
                  data={"artifact": art["id"], "final": rel})


def promote_job(conn, job_id: str, *, ws: Workspace, clock=time.time, hook: Hook | None = None) -> dict:
    """Idempotent; also the crash reconciler for jobs in `promoting`."""
    hook = hook or (lambda point: None)
    job = get_job(conn, job_id)
    if job["state"] != "promoting":
        raise AbError("E_BAD_TRANSITION", f"job is {job['state']}, not promoting")
    done = []
    try:
        for art in [a for a in job["artifacts"] if a["state"] == "promoted"]:
            _verify_recorded(conn, job, art, ws, clock)      # staging is only cleaned after this passes
        job = get_job(conn, job_id)                          # some may have been reverted to `staged`
        for art in [a for a in job["artifacts"] if a["state"] == "staged"]:
            done.append(_promote_one(conn, job, art, ws, clock, hook))
    except AbError as e:
        with tx(conn):
            conn.execute("UPDATE jobs SET error_json=?, updated_at=? WHERE id=?",
                         (json.dumps(e.to_dict()), clock(), job_id))
            append_event(conn, job_id, "promote_blocked", e.to_dict(), clock())
        return {"status": "blocked", "error": e.to_dict(), "promoted": done}
    with tx(conn):
        _transition(conn, job_id, "succeeded", "succeeded",
                    {"artifacts": [d["final"] for d in done] or None}, clock)
    return {"status": "succeeded", "promoted": done}


def allow_versioned(conn, job_id: str, *, by: str, clock=time.time) -> None:
    """Owner action to unblock a promotion conflict by writing -vN instead (never overwrite)."""
    with tx(conn):
        job = get_job(conn, job_id)
        if job["state"] != "promoting":
            raise AbError("E_BAD_TRANSITION", "job is not promoting")
        policy = {**job["policy"], "allow_versioned": True}
        conn.execute("UPDATE jobs SET policy_json=?, error_json=NULL, updated_at=? WHERE id=?",
                     (json.dumps(policy), clock(), job_id))
        append_event(conn, job_id, "owner_allowed_versioned", {"by": by}, clock())
