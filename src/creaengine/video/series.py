"""Named series settings: <workspace>/series/<name>.toml, snapshotted once per production."""
from __future__ import annotations

import re
import tomllib
from pathlib import PurePosixPath

from ..errors import AbError
from ..jobs import sha256_file
from ..paths import check_output_rel, safe_read_path
from ..workspaces import Workspace

ADAPTER_KINDS = ("voice", "image", "clip", "assemble")
DEFAULTS = {"voice": "en-US-AndrewNeural", "aspect_ratio": "9:16", "size": [1080, 1920],
            "target_seconds": 30, "brand_references": [], "output_dir": "assets/shorts",
            "image_size": None, "style": "", "fit": "contain", "adapters": {}, "clip": {}}


def _bad(message: str) -> AbError:
    return AbError("E_BAD_REQUEST", f"series: {message}")


def load_series(ws: Workspace, name: str) -> dict:
    """The effective settings, with each brand reference pinned to its current hash."""
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,40}", name or ""):
        raise _bad(f"bad series name {name!r}")
    path = safe_read_path(ws.path, f"series/{name}.toml")
    if not path.is_file():
        raise _bad(f"series/{name}.toml not found in the workspace")
    try:
        raw = tomllib.loads(path.read_text())
    except tomllib.TOMLDecodeError as e:
        raise _bad(f"invalid TOML: {e}") from None
    unknown = set(raw) - set(DEFAULTS)
    if unknown:
        raise _bad(f"unknown setting(s): {sorted(unknown)}")
    s = {**DEFAULTS, **raw}
    if not (isinstance(s["size"], list) and len(s["size"]) == 2 and all(isinstance(v, int) and v > 0 for v in s["size"])):
        raise _bad("size must be [width, height]")
    w, h = s["size"]
    m = re.fullmatch(r"(\d+):(\d+)", str(s["aspect_ratio"]))
    if not m or w * int(m.group(2)) != h * int(m.group(1)):
        raise _bad(f"size {w}x{h} does not match aspect_ratio {s['aspect_ratio']}")
    if s["fit"] not in ("contain", "cover", "extend"):
        raise _bad("fit must be 'contain', 'cover' or 'extend'")
    if set(s["adapters"]) - set(ADAPTER_KINDS):
        raise _bad(f"adapters may only name {list(ADAPTER_KINDS)}")
    check_output_rel(ws.path, ws.output_roots, str(PurePosixPath(s["output_dir"]) / "probe"))
    refs = {}
    for rel in s["brand_references"]:
        p = safe_read_path(ws.path, rel)
        if p.is_symlink() or not p.is_file():
            raise _bad(f"brand reference {rel} is not a file in the workspace")
        refs[rel] = sha256_file(p)
    if s["adapters"].get("image") == "flow-mcp" and len(refs) > 3:
        raise _bad("flow-mcp takes at most 3 brand_references; keep the 3 that matter")
    return {**s, "name": name, "brand_references": refs}
