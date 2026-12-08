"""MCP surface for the Director. Deliberately has NO approve/deny/recover/allow-versioned tool:
those are owner CLI actions (docs/SECURITY_MODEL.md#approval-enforcement)."""
from __future__ import annotations

import functools
import inspect
import time
from pathlib import Path

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

from . import briefs, jobs, service
from .errors import AbError
from .registry import Registry
from .store import connect
from .video import surface as video
from .workspaces import get_workspace, workspace_keys

OWNER_ONLY = {"approve", "deny", "recover", "allow_versioned", "adopt", "retry", "abandon"}


def create_server(db_path: str | Path, workspace: str | Path, registry: Registry | None = None) -> FastMCP:
    reg = registry or Registry.default()
    mcp = FastMCP("creaEngine")

    def db():
        return connect(db_path)

    def scoped(c, job_id: str) -> dict:
        """The job, only if it belongs to THIS server's workspace. A job in another workspace is
        reported exactly like a missing one so its existence is not disclosed."""
        ws = get_workspace(c, workspace)
        job = jobs.get_job(c, job_id)
        if job["workspace"] not in workspace_keys(c, ws.path):
            raise AbError("E_NOT_FOUND", f"no such job {job_id}")
        return job

    def guard(fn):
        @functools.wraps(fn)
        def wrapper(*a, **k):
            c = db()
            try:
                return fn(c, *a, **k)
            except AbError as e:
                raise ToolError(f"{e.code}: {e.message} {e.hint}".strip()) from e
            finally:
                c.close()
        sig = inspect.signature(fn)
        wrapper.__signature__ = sig.replace(parameters=list(sig.parameters.values())[1:])
        return wrapper

    @mcp.tool
    @guard
    def list_capabilities(c) -> list[dict]:
        """List registered capabilities (adapter, cost class, approval need)."""
        return [x.to_dict() for x in reg.all()]

    @mcp.tool
    @guard
    def scan_briefs(c) -> list[dict]:
        """Classify every brief in the workspace: submittable, not_ready, batch, invalid."""
        return briefs.scan(get_workspace(c, workspace))

    @mcp.tool
    @guard
    def submit_brief(c, path: str, prefer: list[str] | None = None, allow_versioned: bool = False) -> dict:
        """Create a job from a status: ready brief (idempotent). Never edits the brief."""
        return service.submit_brief(c, reg, workspace, path, prefer=prefer, allow_versioned=allow_versioned)

    @mcp.tool
    @guard
    def submit_job(c, type: str, spec: dict, outputs: list[str], prefer: list[str] | None = None,
                   allow_versioned: bool = False) -> dict:
        """Create a generic job (idempotent)."""
        return service.submit_job(c, reg, workspace, type, spec, outputs, prefer=prefer,
                                  allow_versioned=allow_versioned)

    @mcp.tool
    @guard
    def get_job(c, id: str, events: int = 10) -> dict:
        """Job state, attempts, staged artifacts with validation facts, recent events."""
        scoped(c, id)
        return jobs.get_job(c, id, events=events)

    @mcp.tool
    @guard
    def list_jobs(c, state: str | None = None, limit: int = 50) -> list[dict]:
        """List jobs, newest first."""
        return jobs.list_jobs(c, state, limit, workspace=workspace_keys(c, get_workspace(c, workspace).path))

    @mcp.tool
    @guard
    def wait_job(c, id: str, timeout_s: float = 10.0) -> dict:
        """Bounded wait (max 20 s) until the job leaves a transient state."""
        end = time.monotonic() + min(max(timeout_s, 0), 20)
        calm = {"awaiting_approval", "needs_manual", "awaiting_review", "outcome_unknown",
                "succeeded", "failed", "cancelled", "denied"}
        while True:
            j = scoped(c, id)
            if j["state"] in calm or time.monotonic() >= end:
                return j
            time.sleep(0.2)

    @mcp.tool
    @guard
    def review(c, id: str, decision: str, note: str = "", requeue: bool = False) -> dict:
        """Director review of the STAGED artifact: accept (then promoted by the worker) or reject."""
        scoped(c, id)
        return jobs.review(c, id, decision, note, by="director", requeue=requeue)

    @mcp.tool
    @guard
    def cancel_job(c, id: str) -> dict:
        """Cancel a job (running jobs are cancelled cooperatively by the worker)."""
        scoped(c, id)
        return jobs.cancel(c, id, by="director")

    @mcp.tool
    @guard
    def explain_route(c, type: str, prefer: list[str] | None = None) -> dict:
        """Dry-run routing: which adapter would be chosen and whether approval is needed."""
        r = reg.explain(reg.capability_for_type(type), prefer)
        r.pop("chosen_cap")
        return r

    video.add_mcp(mcp, guard, workspace, reg)
    return mcp
