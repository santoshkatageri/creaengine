"""TEST-ONLY adapter. Simulates harness behaviours (success, timeout, crash, ambiguity)
with no network and no subscription usage. Never registered unless allow_fake is set."""
from __future__ import annotations

import struct
import zlib
from pathlib import Path

from .base import Adapter, RunContext, RunResult


def make_png(width: int, height: int, *, alpha: bool = False, color=(0, 0, 255), a: int = 255) -> bytes:
    def chunk(t: bytes, d: bytes) -> bytes:
        c = struct.pack(">I", len(d)) + t + d
        return c + struct.pack(">I", zlib.crc32(t + d) & 0xFFFFFFFF)
    ct, px = (6, bytes((*color, a))) if alpha else (2, bytes(color))
    raw = b"".join(b"\x00" + px * width for _ in range(height))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, ct, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


class FakeAdapter(Adapter):
    id = "fake"
    kind = "fake"

    def __init__(self, store_dir: Path | str):
        self.store = Path(store_dir)          # stands in for a harness-owned output store

    def collect(self, thread_ref: str, job: dict) -> list[Path]:
        d = self.store / thread_ref
        return sorted(p for p in d.iterdir() if p.is_file()) if d.is_dir() else []

    def _png(self, f: dict) -> bytes:
        w, h = f.get("size", (64, 64))
        return make_png(w, h, alpha=f.get("alpha", False), color=tuple(f.get("color", (0, 0, 255))),
                        a=f.get("alpha_value", 255))

    def run(self, ctx: RunContext) -> RunResult:
        f = ctx.job["spec"].get("fake", {})
        mode = f.get("mode", "ok")
        if "only_attempt" in f and ctx.attempt["n"] != f["only_attempt"]:
            mode = "ok"                      # misbehave on one attempt only (crash-recovery tests)
        ref = f"fake-{ctx.job['id']}-{ctx.attempt['n']}"
        name = f.get("name") or Path(ctx.job["outputs"][0]).name
        store = self.store / ref
        if mode == "raise":
            raise RuntimeError("fake adapter crashed")
        if mode == "retryable" and ctx.attempt["n"] <= f.get("fail_times", 1):
            return RunResult("retryable", message="simulated transient failure")
        if mode == "unknown":
            return RunResult("unknown", message="simulated ambiguous exit")
        if mode == "terminal":
            return RunResult("terminal", message="simulated refusal")
        ctx.report_thread_ref(ref)
        if mode in ("store_only", "two_in_store"):
            store.mkdir(parents=True, exist_ok=True)
            (store / name).write_bytes(self._png(f))
            if mode == "two_in_store":
                (store / ("other-" + name)).write_bytes(self._png({**f, "color": (255, 0, 0)}))
            return RunResult("unknown", message="finished writing store, then 'crashed'")
        if mode in ("sleep", "sleep_then_ok"):
            if ctx.cancel_event.wait(f.get("seconds", 30)):
                return RunResult("cancelled", message="cancelled while sleeping")
        data = self._png(f)
        out = ctx.staging_dir / name
        out.write_bytes(data)
        files = [out]
        if mode == "extra_files":
            extra = ctx.staging_dir / ("extra-" + name)
            extra.write_bytes(data)
            files.append(extra)
        return RunResult("ok", files=files, message="fake ok")
