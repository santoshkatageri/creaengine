"""Adapter contract (docs/ADAPTER_CONTRACT.md). Adapters know nothing about SQLite,
approvals or promotion; they write only inside ctx.staging_dir."""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Literal

Status = Literal["ok", "retryable", "terminal", "needs_manual", "unknown", "cancelled"]


@dataclass
class RunContext:
    job: dict
    attempt: dict
    staging_dir: Path
    workspace: Path
    deadline: float
    cancel_event: threading.Event
    report_thread_ref: Callable[[str], None]
    clock: Callable[[], float] = time.time


@dataclass
class RunResult:
    status: Status
    files: list = field(default_factory=list)
    message: str = ""
    details: dict = field(default_factory=dict)


class Adapter:
    id = "base"
    kind = "base"

    def preflight(self) -> dict:
        return {"ok": True}

    def run(self, ctx: RunContext) -> RunResult:           # pragma: no cover - interface
        raise NotImplementedError

    def collect(self, thread_ref: str, job: dict) -> list[Path]:
        """Observed-strategy lookup of artifacts by harness reference. Not a guaranteed
        interface: callers must treat 0 or >1 distinct results as UNRESOLVED."""
        return []
