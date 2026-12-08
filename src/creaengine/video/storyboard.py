"""Storyboard (JSON in the workspace) -> job arguments for the local build-video step.

{"output": "assets/video/x.mp4", "voice": "...mp3", "size": [1080, 1920],
 "fit": "contain" (default, black bars) | "cover" (crop) | "extend" (grow the background); proportions are never changed,
 "scenes": [{"source": still or clip, "until": seconds (omit on the last scene),
             "trim": s, "speed": x,                      # clips; the last frame is then held
             "camera": [[t, zoom, cx, cy], ...],         # t in video seconds, cx/cy as 0..1
             "pulses": [[x, y], ...],                    # dots travelling the path, 0..1
             "label": {"text": ..., "style": "alert"|"info"|"code", "from": t}}],
 "captions": [[start, end, text], ...]}
"""
from __future__ import annotations

import json
from pathlib import PurePosixPath

from ..errors import AbError
from ..jobs import sha256_file
from ..paths import safe_read_path
from ..workspaces import Workspace


def _bad(message: str) -> AbError:
    return AbError("E_BRIEF_INVALID", f"storyboard: {message}")


def load_storyboard(ws: Workspace, rel: str) -> dict:
    def regular(r) -> str:
        p = safe_read_path(ws.path, str(r))
        if p.is_symlink() or not p.is_file():
            raise _bad(f"{r} is not a file in the workspace")
        return str(r)

    regular(rel)
    try:
        b = json.loads(safe_read_path(ws.path, rel).read_text())
        out, voice, scenes = str(b["output"]), regular(b["voice"]), list(b["scenes"])
        if PurePosixPath(out).suffix != ".mp4":
            raise _bad("output must be an .mp4")
        if b.get("fit", "contain") not in ("contain", "cover", "extend"):
            raise _bad("fit must be 'contain', 'cover' or 'extend'")
        if not scenes:
            raise _bad("no scenes")
        files, previous = [rel, voice], 0.0
        for i, s in enumerate(scenes):
            files.append(regular(s["source"]))
            if i < len(scenes) - 1:
                if float(s["until"]) <= previous:
                    raise _bad("'until' times must increase")
                previous = float(s["until"])
    except (KeyError, TypeError, ValueError) as e:
        raise _bad(f"{type(e).__name__}: {e}") from None
    inputs = {f: sha256_file(safe_read_path(ws.path, f)) for f in files}
    return {"type_": "assemble", "spec": {"storyboard": b}, "inputs": inputs,
            "outputs": [out, str(PurePosixPath(out).with_suffix(".srt"))],
            "source": {"kind": "storyboard", "path": rel, "sha256": inputs[rel]}}
