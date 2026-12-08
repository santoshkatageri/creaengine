"""Free narration via Edge TTS (online: the text is sent to Microsoft's service).

Runs `<python> -I -m edge_tts` with an interpreter the owner names in capabilities.toml."""
from __future__ import annotations

import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

from .base import Adapter, RunContext, RunResult

ENV_ALLOW = ("PATH", "HOME", "LANG", "TMPDIR")
VOICE = "en-US-AndrewNeural"


class EdgeTtsAdapter(Adapter):
    id = "edge-tts"
    kind = "cli"

    def __init__(self, python: str = sys.executable, voice: str = VOICE):
        self.python, self.voice = python, voice

    def run(self, ctx: RunContext) -> RunResult:
        text = str(ctx.job["spec"].get("text") or "").strip()
        if not text:
            return RunResult("terminal", message="job spec has no text to speak")
        voice = str(ctx.job["spec"].get("voice") or self.voice)
        if not re.fullmatch(r"[A-Za-z]{2,3}-[A-Za-z0-9-]+", voice):
            return RunResult("terminal", message="job spec names an invalid voice")
        out = ctx.staging_dir / Path(ctx.job["outputs"][0]).name
        script = ctx.staging_dir / ".narration.txt"
        script.write_text(text)
        argv = [self.python, "-I", "-m", "edge_tts", "--voice", voice, "--rate=+0%",
                "--pitch=+0Hz", "--file", str(script), "--write-media", str(out)]
        try:
            proc = subprocess.Popen(argv, cwd=ctx.staging_dir, start_new_session=True,
                                    env={k: os.environ[k] for k in ENV_ALLOW if k in os.environ},
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL)
        except OSError as e:
            return RunResult("terminal", message=f"cannot start voice tool: {e}")
        while proc.poll() is None:
            if ctx.cancel_event.wait(0.1) or time.time() >= ctx.deadline:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                proc.wait()
                return RunResult("cancelled" if ctx.cancel_event.is_set() else "retryable",
                                 message="voice tool stopped")
        if proc.returncode != 0 or not out.is_file():
            return RunResult("retryable", message=f"voice tool exited {proc.returncode}")
        return RunResult("ok", files=[out])
