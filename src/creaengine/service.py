"""Operations shared by the MCP server and the owner CLI (no approve/recover here)."""
from __future__ import annotations

import time

from . import briefs, jobs
from .registry import Registry
from .workspaces import get_workspace


def submit_brief(conn, registry: Registry, workspace, rel: str, *, prefer=None,
                 allow_versioned=False, clock=time.time) -> dict:
    ws = get_workspace(conn, workspace)
    args = briefs.load_brief(ws, rel)
    job, dup = jobs.submit(conn, registry=registry, ws=ws, prefer=prefer,
                           allow_versioned=allow_versioned, clock=clock, **args)
    return {"job": job, "deduplicated": dup}


def submit_storyboard(conn, registry: Registry, workspace, rel: str, *, allow_versioned=False,
                      clock=time.time) -> dict:
    from .video.storyboard import load_storyboard      # `crea build`: a video-layer job definition
    ws = get_workspace(conn, workspace)
    job, dup = jobs.submit(conn, registry=registry, ws=ws, allow_versioned=allow_versioned, clock=clock,
                           **load_storyboard(ws, rel))
    return {"job": job, "deduplicated": dup}


def submit_job(conn, registry: Registry, workspace, type_: str, spec: dict, outputs: list[str], *,
               prefer=None, allow_versioned=False, clock=time.time) -> dict:
    ws = get_workspace(conn, workspace)
    job, dup = jobs.submit(conn, registry=registry, ws=ws, type_=type_, spec=spec, outputs=outputs,
                           prefer=prefer, allow_versioned=allow_versioned, clock=clock)
    return {"job": job, "deduplicated": dup}
