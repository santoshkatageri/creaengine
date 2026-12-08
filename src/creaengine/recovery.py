"""Ambiguous-outcome recovery (docs/JOB_CONTRACT.md#ambiguous-outcome-recovery).

reconcile(): read-only evidence search, never spends, never guesses. Zero or several distinct
candidates give an explicit `unresolved` result; the newest file is never selected.
Owner actions (adopt / retry / abandon) are CLI-only functions here, never MCP tools.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from .adapters.base import Adapter
from .errors import AbError
from .jobs import _transition, get_job, sha256_file
from .pipeline import stage_candidates
from .store import append_event, tx
from .workspaces import Workspace


def _unknown_attempt(conn, job_id: str):
    a = conn.execute("SELECT * FROM attempts WHERE job_id=? AND state='unknown' ORDER BY n DESC LIMIT 1",
                     (job_id,)).fetchone()
    if a is None:
        raise AbError("E_NOT_FOUND", "no unresolved attempt for this job")
    return a


def _evidence(a, adapter: Adapter | None, job: dict) -> list[Path]:
    found: list[Path] = []
    if a["thread_ref"] and adapter is not None:
        found += list(adapter.collect(a["thread_ref"], job))
    if a["staging_dir"] and Path(a["staging_dir"]).is_dir():
        found += [p for p in sorted(Path(a["staging_dir"]).iterdir()) if p.is_file() and not p.is_symlink()]
    # same bytes seen in two places (harness store + staging copy) are ONE candidate
    distinct: dict[str, Path] = {}
    for p in found:
        distinct.setdefault(sha256_file(p), p)
    return list(distinct.values())


def reconcile(conn, job_id: str, *, adapters: dict[str, Adapter], ws: Workspace, clock=time.time) -> dict:
    job = get_job(conn, job_id)
    if job["state"] != "outcome_unknown":
        raise AbError("E_BAD_TRANSITION", f"job is {job['state']}, not outcome_unknown")
    a = _unknown_attempt(conn, job_id)
    try:
        cands = _evidence(a, adapters.get(job["adapter"]), job)
    except OSError as e:
        res = {"status": "unresolved", "reason": "unreadable", "detail": str(e)}
        _note(conn, job_id, res, clock)
        return res
    if len(cands) == 0:
        res = {"status": "unresolved", "reason": "no_candidates", "thread_ref": a["thread_ref"]}
    elif len(cands) > 1:
        res = {"status": "unresolved", "reason": "multiple_candidates", "candidates": [str(c) for c in cands]}
    else:
        res = stage_candidates(conn, job_id, a["id"], cands, ws, allow_rename=True, clock=clock)
        if res["status"] == "staged":
            with tx(conn):
                append_event(conn, job_id, "recovered_by_collection",
                             {"attempt_id": a["id"], "thread_ref": a["thread_ref"]}, clock())
            return res
    _note(conn, job_id, res, clock)
    return res


def _note(conn, job_id, res, clock) -> None:
    with tx(conn):
        last = conn.execute("SELECT data_json FROM job_events WHERE job_id=? AND kind='recovery_unresolved' "
                            "ORDER BY seq DESC LIMIT 1", (job_id,)).fetchone()
        if last and json.loads(last["data_json"]) == res:
            return
        append_event(conn, job_id, "recovery_unresolved", res, clock())


def adopt(conn, job_id: str, file: str | Path, *, ws: Workspace, by: str, clock=time.time) -> dict:
    """Owner picked a file explicitly (still staged and validated, still needs review)."""
    a = _unknown_attempt(conn, job_id)
    res = stage_candidates(conn, job_id, a["id"], [Path(file)], ws, allow_rename=True, clock=clock)
    if res["status"] == "staged":
        with tx(conn):
            append_event(conn, job_id, "owner_adopted", {"by": by, "file": str(file)}, clock())
    return res


def retry(conn, job_id: str, *, by: str, clock=time.time) -> None:
    """Owner accepts a possible duplicate spend: fresh approval needed (spend) or requeue (free)."""
    with tx(conn):
        job = get_job(conn, job_id)
        a = _unknown_attempt(conn, job_id)
        conn.execute("UPDATE attempts SET state='retry_authorized' WHERE id=?", (a["id"],))
        conn.execute("UPDATE jobs SET max_attempts=max_attempts+1 WHERE id=?", (job_id,))
        to = "queued" if job["cost"] == "free" else "awaiting_approval"
        append_event(conn, job_id, "owner_retry", {"by": by, "may_duplicate_spend": job["cost"] != "free",
                                                  "prior_attempt": a["id"]}, clock())
        _transition(conn, job_id, to, "owner_retry_state", {}, clock)


def abandon(conn, job_id: str, *, by: str, clock=time.time) -> None:
    with tx(conn):
        _transition(conn, job_id, "failed", "owner_abandoned", {"by": by}, clock,
                    error=AbError("E_ABANDONED", "owner abandoned an unresolved outcome").to_dict())
