"""Local video assembly (Pillow frames piped to ffmpeg). Free, offline, no model calls."""
from __future__ import annotations

import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from ..errors import AbError
from ..jobs import sha256_file
from ..paths import safe_read_path
from .base import Adapter, RunContext, RunResult

FPS = 30
STILL = (".png", ".jpg", ".jpeg", ".webp")
FONTS = "/System/Library/Fonts/Supplemental/"
# contain: whole picture, black bars. cover: fill, cropping the overflow.
# extend: whole picture, spare space filled from its own plain background (stills; clips use contain).
FIT = ("contain", "cover", "extend")
STYLES = {"alert": ("Arial Rounded Bold", "white", (214, 48, 36)), "good": ("Arial Rounded Bold", "white", (30, 142, 62)),
          "info": ("Arial Rounded Bold", "white", (14, 20, 32)),
          "code": ("Courier New Bold", (150, 255, 170), (14, 20, 32))}


class Stopped(Exception):
    pass


def _ease(x):
    x = min(1.0, max(0.0, x))
    return x * x * (3 - 2 * x)


def _camera(keys, t):
    """keys: [[t, zoom, cx, cy], ...]; eased between them, held outside them."""
    if not keys:
        return 1.0, 0.5, 0.5
    if t <= keys[0][0]:
        return tuple(keys[0][1:])
    for a, b in zip(keys, keys[1:]):
        if t <= b[0]:
            k = _ease((t - a[0]) / ((b[0] - a[0]) or 1))
            return tuple(x + (y - x) * k for x, y in zip(a[1:], b[1:]))
    return tuple(keys[-1][1:])


def _along(path, u):
    i = min(int(u * (len(path) - 1)), len(path) - 2)
    f = u * (len(path) - 1) - i
    (ax, ay), (bx, by) = path[i], path[i + 1]
    return ax + (bx - ax) * f, ay + (by - ay) * f


def _label(frame, label, t):
    from PIL import ImageDraw, ImageFont
    start = float(label.get("from", 0))
    if t < start:
        return
    green, text = str(label.get("green", "")), str(label["text"])
    if green and text.startswith(green) and text[len(green):].strip():   # first words in their own green box
        y = float(label.get("y", 0.115))
        _label(frame, {**label, "text": green, "green": "", "style": "good"}, t)
        _label(frame, {**label, "text": text[len(green):].strip(), "green": "",
                       "y": y + frame.size[0] * 0.089 * 1.9 / frame.size[1]}, t)
        return
    style = label.get("style", "info")
    face, fg, bg = STYLES.get(style, STYLES["info"])
    W, H = frame.size
    text, d = str(label["text"]), ImageDraw.Draw(frame)

    def font(size):
        try:
            return ImageFont.truetype(f"{FONTS}{face}.ttf", size)
        except OSError:
            return ImageFont.load_default(size)

    size = max(8, round(W * 0.089))
    f = font(size)
    width = d.textlength(text, font=f)
    if width > W * 0.84:                       # shrink long labels to fit
        f = font(max(8, int(size * W * 0.84 / width)))
        width = d.textlength(text, font=f)
    x, y, pad = (W - width) / 2, H * float(label.get("y", 0.115)), W * 0.037
    d.rounded_rectangle([x - pad, y - size * 0.8, x + width + pad, y + size * 0.8], pad * 0.7, fill=bg)
    if style == "code":                        # typed out
        shown = text[:max(0, int((t - start) * 9))]
        text = shown + ("_" if len(shown) < len(text) else "")
    d.text((x, y), text, font=f, fill=fg, anchor="lm")


def _plain(strip) -> bool:
    """True when an edge is nearly all one background colour (nothing is cut off by it)."""
    raw = strip.convert("RGB").tobytes()
    pixels = [raw[i:i + 3] for i in range(0, len(raw), 3)]
    middle = [sorted(p[i] for p in pixels)[len(pixels) // 2] for i in range(3)]
    return sum(max(abs(p[i] - middle[i]) for i in range(3)) <= 40 for p in pixels) >= 0.9 * len(pixels)


def _extend_still(image, size):
    """Place the whole picture, then grow only its plain edges. A picture cut off on one side (a person
    at the bottom edge) stays against that side."""
    from PIL import Image, ImageFilter, ImageOps
    W, H = size
    inner = ImageOps.contain(image, size, Image.LANCZOS)
    w, h = inner.size
    vertical = H - h > W - w
    spare = (H - h) if vertical else (W - w)
    first = (0, 0, w, 4) if vertical else (0, 0, 4, h)
    last = (0, h - 4, w, h) if vertical else (w - 4, 0, w, h)
    plain = [_plain(inner.crop(first)), _plain(inner.crop(last))]
    before = spare // 2 if plain[0] == plain[1] else (spare if plain[0] else 0)
    canvas = Image.new("RGB", size, (0, 0, 0))
    offset = (0, before) if vertical else (before, 0)
    for ok, box, length, at in ((plain[0], first, before, 0), (plain[1], last, spare - before, before + (h if vertical else w))):
        if ok and length > 0:
            strip = inner.crop(box).resize((w, 1) if vertical else (1, h), Image.BOX)
            strip = strip.filter(ImageFilter.GaussianBlur(12))
            canvas.paste(strip.resize((w, length) if vertical else (length, h)), (0, at) if vertical else (at, 0))
    canvas.paste(inner, offset)
    return canvas


def _fit_still(image, size, fit):
    """Scale to the frame without changing proportions."""
    from PIL import Image, ImageOps
    if fit == "cover":
        return ImageOps.fit(image, size, Image.LANCZOS)
    if fit == "extend":
        return _extend_still(image, size)
    return ImageOps.pad(image, size, Image.LANCZOS, color=(0, 0, 0))


def _fit_filter(width, height, fit) -> str:
    """The same policy for clips; non-square source pixels are squared first."""
    square = "scale=iw*sar:ih,setsar=1"
    if fit == "cover":
        return f"{square},scale={width}:{height}:force_original_aspect_ratio=increase,crop={width}:{height},setsar=1"
    return (f"{square},scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2:black,setsar=1")


class AssembleAdapter(Adapter):
    id = "assemble"
    kind = "local"

    def preflight(self) -> dict:
        return {"ok": bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))}

    def run(self, ctx: RunContext) -> RunResult:
        try:
            files = self._build(ctx)
        except Stopped:
            return RunResult("cancelled" if ctx.cancel_event.is_set() else "retryable", message="build stopped")
        except AbError as e:
            return RunResult("terminal", message=f"{e.code}: {e.message}")
        except Exception as e:
            return RunResult("terminal", message=f"build failed: {type(e).__name__}: {e}"[:500])
        return RunResult("ok", files=files)

    def _source(self, ctx, rel) -> Path:
        p = safe_read_path(ctx.workspace, rel)
        if p.is_symlink() or not p.is_file():
            raise AbError("E_PATH_ESCAPE", f"{rel} is not a file in the workspace")
        want = (ctx.job.get("inputs") or {}).get(rel)
        if want and sha256_file(p) != want:
            raise AbError("E_INPUT_CHANGED", f"{rel} changed since submit")
        return p

    def _build(self, ctx: RunContext) -> list[Path]:
        board = ctx.job["spec"]["storyboard"]
        W, H = (int(v) for v in board.get("size", (1080, 1920)))
        fit = board.get("fit", "contain")
        if fit not in FIT:
            raise AbError("E_BRIEF_INVALID", f"fit must be one of {list(FIT)}")
        voice = self._source(ctx, board["voice"])
        total = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of",
                                      "csv=p=0", str(voice)], capture_output=True, text=True, check=True).stdout)
        names = [Path(o).name for o in ctx.job["outputs"]]
        video = ctx.staging_dir / next(n for n in names if n.endswith(".mp4"))
        srt = ctx.staging_dir / next(n for n in names if n.endswith(".srt"))
        scenes = board["scenes"]
        ends = [float(s["until"]) for s in scenes[:-1]] + [total]
        with tempfile.TemporaryDirectory() as tmp:
            silent = Path(tmp) / "silent.mp4"
            enc = subprocess.Popen(
                ["ffmpeg", "-v", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", str(FPS),
                 "-i", "-", "-c:v", "libx264", "-crf", "18", "-pix_fmt", "yuv420p", str(silent)],
                stdin=subprocess.PIPE, stderr=subprocess.DEVNULL)
            try:
                n = 0
                for i, (scene, end) in enumerate(zip(scenes, ends)):
                    n = self._scene(ctx, scene, n, round(end * FPS), (W, H), Path(tmp) / f"s{i}", enc.stdin, fit)
                enc.stdin.close()
                if enc.wait() != 0:
                    raise RuntimeError("video encoder failed")
            finally:
                if enc.poll() is None:
                    enc.kill()
                    enc.wait()
            subprocess.run(["ffmpeg", "-v", "error", "-n", "-i", str(silent), "-i", str(voice), "-map", "0:v",
                            "-map", "1:a", "-c:v", "copy", "-c:a", "aac", "-b:a", "192k", "-movflags",
                            "+faststart", str(video)], check=True, timeout=300)

        def stamp(t):
            ms = round(float(t) * 1000)
            return f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:{ms // 1000 % 60:02d},{ms % 1000:03d}"

        srt.write_text("".join(f"{i}\n{stamp(a)} --> {stamp(b)}\n{text}\n\n"
                               for i, (a, b, text) in enumerate(board.get("captions", []), 1)))
        return [video, srt]

    def _scene(self, ctx, scene, first, last, size, tmp: Path, sink, fit: str) -> int:
        from PIL import Image, ImageDraw
        W, H = size
        source = self._source(ctx, scene["source"])
        if source.suffix.lower() in STILL:
            frames = [source]
        else:                                  # clip: decode to files, hold the last one
            tmp.mkdir()
            trim = ["-t", str(float(scene["trim"]))] if scene.get("trim") else []
            speed = float(scene.get("speed", 1))
            subprocess.run(["ffmpeg", "-v", "error", *trim, "-i", str(source), "-vf",
                            f"setpts=(PTS-STARTPTS)/{speed},fps={FPS},{_fit_filter(W, H, fit)}", "-frames:v",
                            str(max(1, last - first)), str(tmp / "%05d.png")], check=True, timeout=300)
            frames = sorted(tmp.glob("*.png"))
        loaded = (None, None)
        path = [(x * W, y * H) for x, y in scene.get("pulses", [])]
        for n in range(first, last):
            if ctx.cancel_event.is_set() or time.time() >= ctx.deadline:
                raise Stopped
            t = n / FPS
            current = frames[min(n - first, len(frames) - 1)]
            if loaded[0] != current:
                with Image.open(current) as im:
                    loaded = (current, _fit_still(im.convert("RGB"), size, fit))
            frame = loaded[1].copy()
            if len(path) > 1:
                d, r = ImageDraw.Draw(frame, "RGBA"), W * 0.01
                for k in range(3):
                    x, y = _along(path, 1 - (t * 0.8 + k / 3) % 1)
                    d.ellipse([x - 2.2 * r, y - 2.2 * r, x + 2.2 * r, y + 2.2 * r], fill=(255, 190, 40, 90))
                    d.ellipse([x - r, y - r, x + r, y + r], fill=(255, 255, 235, 255))
            z, cx, cy = _camera(scene.get("camera"), t)
            if z > 1:
                w, h = W / z, H / z
                left, top = min(max(cx * W - w / 2, 0), W - w), min(max(cy * H - h / 2, 0), H - h)
                frame = frame.resize(size, Image.BICUBIC, box=(left, top, left + w, top + h))
            if scene.get("label"):
                _label(frame, scene["label"], t)
            sink.write(frame.tobytes())
        return max(first, last)
