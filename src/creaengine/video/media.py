"""Mechanical media checks: magic-byte typing plus a full Pillow decode. Subjective checks belong to review."""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

from ..validation import Validation
from . import shorts

EXT_MIME = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
            ".webp": "image/webp", ".svg": "image/svg+xml", ".pdf": "application/pdf",
            ".mp3": "audio/mpeg", ".mp4": "video/mp4", ".srt": "application/x-subrip"}
TEXT_MIME = {".txt": "text/plain", ".md": "text/markdown", ".json": "application/json"}


def validate_text(path: Path, *, output_rel: str, schema: str | None, max_bytes: int) -> Validation:
    """Text hand-offs have no magic bytes: they must be non-empty UTF-8, parse, and match their schema."""
    size, mime = path.stat().st_size, TEXT_MIME[Path(output_rel).suffix.lower()]
    facts, fails = {"bytes": size, "mime": mime}, []
    if size == 0 or size > min(max_bytes, 1 << 20):
        fails.append({"check": "size", "expected": "1 byte to 1 MiB", "actual": size})
    else:
        try:
            shorts.check_content(path.read_bytes(), json_file=mime == "application/json", schema=schema)
        except ValueError as e:
            fails.append({"check": "content", "expected": schema or mime, "actual": str(e)[:200]})
    return Validation(ok=not fails, facts=facts, failures=fails)


def validate_job_artifact(path: Path, *, job: dict, output_rel: str, max_bytes: int) -> Validation:
    spec = job["spec"]
    if Path(output_rel).suffix.lower() in TEXT_MIME:
        return validate_text(path, output_rel=output_rel, schema=spec.get("content_schema"), max_bytes=max_bytes)
    return validate_artifact(path, output_rel=output_rel, size=parse_size(spec.get("target_size")),
                             alpha=bool(spec.get("alpha")), max_bytes=max_bytes)


def parse_size(s) -> tuple[int, int] | None:
    m = re.fullmatch(r"\s*(\d+)\s*[xX×]\s*(\d+)\s*", str(s or ""))
    return (int(m.group(1)), int(m.group(2))) if m else None


def inspect_file(path: Path) -> dict:
    """Identify the file type by magic bytes only. Raster dimensions, alpha and integrity come from
    `decode_raster` (Pillow); there is deliberately no hand-written header parser, so malformed input
    cannot raise from here."""
    with open(path, "rb") as f:
        head = f.read(64 * 1024)
    fmt = None
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        fmt = "png"
    elif head[:3] == b"\xff\xd8\xff":
        fmt = "jpeg"
    elif head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        fmt = "webp"
    elif head[:5] == b"%PDF-":
        fmt = "pdf"
    elif head[:3] == b"ID3" or (len(head) > 1 and head[0] == 0xFF and head[1] & 0xE0 == 0xE0):
        fmt = "mp3"
    elif head[4:8] == b"ftyp":
        fmt = "mp4"
    elif re.match(rb"(\xef\xbb\xbf)?1\r?\n\d\d:\d\d:\d\d,\d{3} --> ", head):
        fmt = "srt"
    elif re.search(rb"<svg[\s>]", head):
        fmt = "svg"
    return {"format": fmt, "width": None, "height": None, "has_alpha": None}


RASTER = ("png", "jpeg", "webp")


def decode_raster(path: Path) -> dict:
    """Fully decode with Pillow (CRCs, inflate, truncation, trailing-chunk checks all happen in load()).

    Returns facts from the DECODED image. `has_alpha` = the file carries an alpha channel or tRNS;
    `transparent_pixels` = at least one pixel is actually not fully opaque. Raises on any decode failure."""
    import warnings
    from PIL import Image, ImageFile
    ImageFile.LOAD_TRUNCATED_IMAGES = False
    Image.MAX_IMAGE_PIXELS = 100_000_000           # larger images are refused (bomb guard), not decoded
    with warnings.catch_warnings(), Image.open(path) as im:
        warnings.simplefilter("error", Image.DecompressionBombWarning)
        fmt = (im.format or "").lower()
        w, h = im.size
        has_alpha = im.mode in ("RGBA", "LA", "PA") or "transparency" in im.info
        im.load()                                  # raises on truncated / corrupt data
        transparent = False
        if has_alpha:
            transparent = im.convert("RGBA").getchannel("A").getextrema()[0] < 255
    if fmt == "png":                               # Pillow tolerates a missing trailer; a complete file has IEND
        with open(path, "rb") as f:
            f.seek(-12, os.SEEK_END)
            if f.read(12) != b"\x00\x00\x00\x00IEND\xaeB`\x82":
                raise ValueError("PNG is truncated: missing IEND trailer")
    return {"format": "jpeg" if fmt == "mpo" else fmt, "width": w, "height": h,
            "has_alpha": has_alpha, "transparent_pixels": transparent, "decoded": True}


def decode_audio(path: Path) -> dict:
    """Full ffmpeg decode plus duration. Raises if ffmpeg is missing or the file does not decode."""
    run = lambda *a: subprocess.run(a, capture_output=True, text=True, timeout=120, check=True)
    r = run("ffmpeg", "-v", "error", "-xerror", "-i", str(path), "-f", "null", "-")
    if r.stderr.strip():
        raise ValueError(r.stderr.strip()[:120])
    d = run("ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path))
    seconds = float(d.stdout.strip())
    if seconds <= 0:
        raise ValueError("audio has no duration")
    return {"duration_s": round(seconds, 2), "decoded": True}


def video_size(path: Path) -> dict:
    r = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                        "stream=width,height", "-of", "csv=p=0:s=x", str(path)],
                       capture_output=True, text=True, timeout=60, check=True)
    size = parse_size(r.stdout.strip())
    if size is None:
        raise ValueError("no video stream")
    return {"width": size[0], "height": size[1]}


def validate_artifact(path: Path, *, output_rel: str, size: tuple[int, int] | None,
                      alpha: bool, max_bytes: int) -> Validation:
    facts = {"bytes": path.stat().st_size}
    fails = []

    def fail(check, expected, actual):
        fails.append({"check": check, "expected": expected, "actual": actual})

    if facts["bytes"] == 0:
        fail("non_empty", True, False)
    if facts["bytes"] > max_bytes:
        fail("max_bytes", max_bytes, facts["bytes"])
    facts.update(inspect_file(path))
    if facts["format"] in RASTER:
        try:
            facts.update(decode_raster(path))
        except Exception as e:                      # any decoder error means the file is not a valid image
            facts["decoded"] = False
            facts["width"] = facts["height"] = None
            fail("decodes", True, f"{type(e).__name__}: {str(e)[:120]}")
    if facts["format"] in ("mp3", "mp4"):
        try:
            facts.update(decode_audio(path))
            if facts["format"] == "mp4":
                facts.update(video_size(path))
        except Exception as e:
            fail("decodes", True, f"{type(e).__name__}: {str(e)[:120]}")
    ext = Path(output_rel).suffix.lower()
    want_mime = EXT_MIME.get(ext)
    fmt = facts["format"]
    mime_of = {"png": "image/png", "jpeg": "image/jpeg", "webp": "image/webp",
               "svg": "image/svg+xml", "pdf": "application/pdf", "mp3": "audio/mpeg", "mp4": "video/mp4", "srt": "application/x-subrip"}
    facts["mime"] = mime_of.get(fmt)
    if want_mime is None:
        fail("known_extension", sorted(EXT_MIME), ext)
    elif facts["mime"] != want_mime:
        fail("magic_matches_extension", want_mime, facts["mime"])
    if size and facts["width"] is not None and (facts["width"], facts["height"]) != size:
        fail("dimensions", f"{size[0]}x{size[1]}", f"{facts['width']}x{facts['height']}")
    elif size and facts["width"] is None and fmt in RASTER and facts.get("decoded") is not False:
        fail("dimensions", f"{size[0]}x{size[1]}", "unreadable")
    if alpha and facts["format"] in RASTER and facts.get("decoded") is not False:
        if facts["has_alpha"] is not True:
            fail("alpha_channel", True, facts["has_alpha"])
        elif facts.get("transparent_pixels") is not True:
            fail("transparent_pixels", True, False)     # an alpha channel that is fully opaque is not transparency
    elif alpha and facts["format"] not in RASTER:
        fail("alpha_channel", True, facts["has_alpha"])
    return Validation(ok=not fails, facts=facts, failures=fails)
