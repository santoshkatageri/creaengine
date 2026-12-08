"""Google Flow clips and pictures (Nano Banana) through the owner's local `flow-mcp` stdio server. Spends Flow credits:
one scene, one variant, Flow-side retries off, and a hard `max_credits` cap from the job spec.
Once a generation has been asked for, anything short of exactly one finished clip is `unknown`."""
from __future__ import annotations

import asyncio
import json
import os
import shutil
import time
from pathlib import Path

from ..errors import AbError
from ..jobs import sha256_file
from ..paths import safe_read_path
from .base import Adapter, RunContext, RunResult

ENV_ALLOW = ("PATH", "HOME", "LANG", "TMPDIR", "USER", "SHELL")
MAX_REFERENCES = 3                                  # what Flow's composer takes


class FlowMcpAdapter(Adapter):
    id = "flow-mcp"
    kind = "mcp"

    def __init__(self, command: str, server: str):
        self.command, self.server = command, server

    def preflight(self) -> dict:
        return {"ok": Path(self.server).is_file() and shutil.which(self.command) is not None}

    def _input(self, ctx: RunContext, rel: str) -> str:
        path = safe_read_path(ctx.workspace, rel)
        if path.is_symlink() or not path.is_file():
            raise AbError("E_PATH_ESCAPE", f"{rel} is not a regular file in the workspace")
        want = (ctx.job.get("inputs") or {}).get(rel)
        if want and sha256_file(path) != want:
            raise AbError("E_INPUT_CHANGED", f"{rel} changed since submit")
        return str(path)

    def scene(self, ctx: RunContext) -> dict:
        spec = ctx.job["spec"]
        picture = ctx.job.get("capability") == "image.generate"
        prompt = str(spec.get("prompt") or "").strip()
        # pictures cost 0 in Flow, so their cap defaults to 0: a quoted price stops the run unspent
        cap = spec.get("max_credits", 0 if picture else None)
        if not prompt or not isinstance(cap, int) or cap < (0 if picture else 1):
            raise AbError("E_BRIEF_INVALID", "flow jobs need a prompt and a positive max_credits (0 for pictures)")
        scene = {"prompt": prompt, "type": "image" if picture else "video", "max_credits": cap,
                 "variants": 1, "retries": 0}
        for key in ("aspect_ratio", "model") if picture else ("duration", "aspect_ratio", "resolution", "model"):
            if spec.get(key):
                scene[key] = spec[key]
        if picture and spec.get("references"):
            if len(spec["references"]) > MAX_REFERENCES:
                raise AbError("E_BRIEF_INVALID", f"Flow takes at most {MAX_REFERENCES} reference pictures")
            scene["reference_images"] = [self._input(ctx, rel) for rel in spec["references"]]
        if not picture and spec.get("first_frame"):
            scene["first_frame"] = self._input(ctx, spec["first_frame"])
        return scene

    def run(self, ctx: RunContext) -> RunResult:
        try:
            scene = self.scene(ctx)
        except AbError as e:
            return RunResult("terminal", message=f"{e.code}: {e.message}")
        state = {"asked": False}
        try:
            return asyncio.run(self._run(ctx, scene, state))
        except Exception as e:
            return RunResult("unknown" if state["asked"] else "terminal", message=f"flow: {e}"[:500])

    async def _run(self, ctx: RunContext, scene: dict, state: dict) -> RunResult:
        from fastmcp import Client
        from fastmcp.client.transports import StdioTransport

        logs = ctx.workspace / ".agentbridge" / "logs" / ctx.job["id"] / str(ctx.attempt["n"])
        output = logs / "flow"
        output.mkdir(parents=True, exist_ok=True)
        env = {k: os.environ[k] for k in ENV_ALLOW if k in os.environ}
        env["FLOW_MCP_OUTPUT"] = str(output)
        transport = StdioTransport(self.command, [self.server], env=env, keep_alive=False,
                                   log_file=logs / "flow-server.log")

        async def call(client, tool, args) -> dict:
            result = await client.call_tool(tool, args)
            return json.loads(result.content[0].text)

        async with Client(transport) as client:
            if ctx.cancel_event.is_set():
                return RunResult("cancelled", message="cancelled before asking Flow")
            state["asked"] = True
            queued = await call(client, "flow_generate", {"project": ctx.job["id"], "scenes": [scene]})
            job_id = queued["jobs"][0]["id"]
            ctx.report_thread_ref(job_id)
            while not ctx.cancel_event.is_set() and time.time() < ctx.deadline:
                answer = await call(client, "flow_wait", {"job_ids": [job_id], "timeout_seconds": 5})
                (logs / "flow-job.json").write_text(json.dumps(answer, indent=2))
                if answer.get("finished"):
                    break
                await asyncio.sleep(1)
            else:
                return RunResult("unknown", message="stopped waiting; Flow may still finish and charge")

        job = answer["jobs"][0]
        files = [Path(f) for f in job.get("files") or []]
        if job.get("status") != "done" or len(files) != 1 or not files[0].resolve().is_relative_to(output.resolve()):
            return RunResult("unknown", message=f"flow job {job.get('status')}: {job.get('error') or files}"[:500])
        out = ctx.staging_dir / Path(ctx.job["outputs"][0]).name
        if out.suffix.lower() == ".png" and files[0].suffix.lower() != ".png":
            from PIL import Image                       # same pixels in the format asked for
            with Image.open(files[0]) as im:
                im.convert("RGB").save(out)
        else:
            shutil.copyfile(files[0], out)
        return RunResult("ok", files=[out], details={"credits": job.get("credits")})
