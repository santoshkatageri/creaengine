"""The one fixed workflow, `shorts/1`: its steps, dependencies and artifact hand-offs.

script -> narration -> timings -> storyboard -> image:<scene> -> clip:<scene> -> assemble
The picture and clip steps are the only dynamic part: one per scene of the ACCEPTED storyboard.
"""
from __future__ import annotations

import json
import re
from pathlib import PurePosixPath

WORKFLOW = "shorts/1"
BASE_STEPS = {"script": [], "narration": ["script"], "timings": ["script", "narration"],
              "storyboard": ["script", "timings"], "assemble": ["narration", "timings", "storyboard"]}
MANUAL_ONLY = ("script", "timings", "storyboard")       # no integration writes these
JOB_TYPE = {"script": "content", "narration": "voice", "timings": "content", "storyboard": "content",
            "image": "image", "clip": "video", "assemble": "assemble"}
ADAPTER_KEY = {"narration": "voice", "image": "image", "clip": "clip", "assemble": "assemble"}
FILES = {"script": "script.txt", "narration": "narration.mp3", "timings": "timings.json",
         "storyboard": "storyboard.json"}
SCENE_ID = r"[a-z0-9][a-z0-9-]{0,30}"


def kind(step: str) -> str:
    return step.split(":", 1)[0]


# ---------------------------------------------------------------- hand-off formats

def _times(rows, label):
    previous = 0.0
    for start, end in rows:
        if not (previous <= float(start) < float(end)):
            raise ValueError(f"{label} times must increase")
        previous = float(end)


def check_content(data: bytes, *, json_file: bool, schema: str | None) -> None:
    """Raises ValueError. Used by the validator, so a bad hand-off never reaches review."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise ValueError("not UTF-8 text") from None
    if "\x00" in text or not text.strip():
        raise ValueError("empty or binary")
    if schema == "shorts.script" and len(text) > 5000:
        raise ValueError("script is longer than 5000 characters")
    if not json_file:
        return
    doc = json.loads(text)
    try:
        if schema == "shorts.timings":
            rows = doc["captions"]
            if not rows or any(not str(r[2]).strip() for r in rows):
                raise ValueError("captions need text")
            _times([(r[0], r[1]) for r in rows], "caption")
        elif schema == "shorts.storyboard":
            scenes = doc["scenes"]
            ids = [s["id"] for s in scenes]
            if not 1 <= len(scenes) <= 12 or len(set(ids)) != len(ids):
                raise ValueError("need 1 to 12 scenes with distinct ids")
            previous = 0.0
            for i, s in enumerate(scenes):
                if not re.fullmatch(SCENE_ID, s["id"]):
                    raise ValueError(f"bad scene id {s['id']!r}")
                if not str(s["image_prompt"]).strip():
                    raise ValueError("every scene needs an image_prompt")
                if "clip" in s and not str(s["clip"]["prompt"]).strip():
                    raise ValueError("a clip needs a prompt")
                if i < len(scenes) - 1:
                    if float(s["until"]) <= previous:
                        raise ValueError("'until' times must increase")
                    previous = float(s["until"])
    except (KeyError, TypeError, IndexError) as e:
        raise ValueError(f"{type(e).__name__}: {e}") from None


def scene_steps(storyboard: dict) -> dict[str, list[str]]:
    """The per-scene steps (and the resulting `assemble` dependencies) of an accepted storyboard."""
    steps, finals = {}, []
    for s in storyboard["scenes"]:
        image = f"image:{s['id']}"
        steps[image] = ["storyboard"]
        finals.append(image)
        if "clip" in s:
            steps[f"clip:{s['id']}"] = ["storyboard", image]
            finals.append(f"clip:{s['id']}")
    steps["assemble"] = BASE_STEPS["assemble"] + finals
    return steps


# ---------------------------------------------------------------- job definitions

def job_args(*, step: str, generation: int, production: str, topic: str, settings: dict,
             accepted: dict[str, list[dict]], read, adjust: dict | None = None) -> dict:
    """Arguments for jobs.submit. `accepted[dep]` lists that step's accepted artifacts
    ({path, sha256}); `read(path)` returns the bytes of one, already hash-checked."""
    k = kind(step)
    adjust = adjust or {}
    scene_id = step.split(":", 1)[1] if ":" in step else None
    folder = PurePosixPath(settings["output_dir"]) / production / step.replace(":", "-") / f"g{generation}"
    inputs = {a["path"]: a["sha256"] for arts in accepted.values() for a in arts}

    def one(dep, suffix=None) -> str:
        return next(a["path"] for a in accepted[dep] if suffix is None or a["path"].endswith(suffix))

    def doc(dep) -> dict:
        return json.loads(read(one(dep)))

    spec: dict = {}
    if k == "script":
        spec = {"content_schema": "shorts.script", "instructions":
                f"Write only the spoken narration for a Short about: {topic}\nAim for about "
                f"{settings['target_seconds']} seconds. Plain text, nothing but the words to be spoken."}
    elif k == "narration":
        spec = {"text": read(one("script")).decode().strip(), "voice": settings["voice"],
                "instructions": f"Record the script with the voice {settings['voice']} as one mp3."}
    elif k == "timings":
        spec = {"content_schema": "shorts.timings", "instructions":
                'Listen to the narration and save caption timings as JSON: '
                '{"captions": [[start_seconds, end_seconds, "text"], ...]}'}
    elif k == "storyboard":
        spec = {"content_schema": "shorts.storyboard", "instructions":
                f"Plan the scenes of a {settings['aspect_ratio']} Short about: {topic}\n"
                'Save JSON: {"scenes": [{"id": "hook", "until": 5.0, "image_prompt": "...", '
                '"clip": {"prompt": "...", "trim": 2.0, "speed": 1.0}, "camera": [[t, zoom, cx, cy]], '
                '"label": {"text": "...", "style": "alert", "from": 1.0}}]}\n'
                "'until' is omitted on the last scene; 'clip', 'camera', 'pulses' and 'label' are optional. "
                "Ask for no text inside pictures or clips: labels are added at assembly."}
    scene = None
    if k in ("image", "clip"):
        scene = next(s for s in doc("storyboard")["scenes"] if s["id"] == scene_id)
    if k == "image":
        refs = settings["brand_references"]
        inputs.update(refs)                       # a changed brand file stops the job before it runs
        prompt = " ".join(filter(None, [scene["image_prompt"], settings["style"], "No text in the picture."]))
        spec = {"prompt": prompt, "instructions": prompt, "references": sorted(refs),
                "aspect_ratio": settings["aspect_ratio"]}
        if settings["image_size"]:
            spec["target_size"] = settings["image_size"]
    elif k == "clip":
        prompt = scene["clip"]["prompt"]
        spec = {**settings["clip"], "prompt": prompt, "instructions": prompt,
                "aspect_ratio": settings["aspect_ratio"], "first_frame": one(f"image:{scene_id}")}

    if k in ("image", "clip"):
        names = [f"{scene_id}.{'png' if k == 'image' else 'mp4'}"]
    elif k == "assemble":
        names = [f"{production}.mp4", f"{production}.srt"]
    else:
        names = [FILES[k]]
    outputs = [str(folder / n) for n in names]

    if k == "assemble":
        plan = doc("storyboard")
        scenes, start = [], 0.0
        for s in plan["scenes"]:
            entry = {key: s[key] for key in ("until", "camera", "pulses", "label") if key in s}
            if "clip" in s:
                entry["source"] = one(f"clip:{s['id']}")
                entry.update({key: s["clip"][key] for key in ("trim", "speed") if key in s["clip"]})
                entry.update(adjust.get("clips", {}).get(s["id"], {}))
            else:
                entry["source"] = one(f"image:{s['id']}")
            change = adjust.get("scenes", {}).get(s["id"], {})
            end = s.get("until", doc("timings")["captions"][-1][1])
            if "push" in change:       # replaces the planned moves with one slow centred zoom
                entry["camera"] = [[start, 1.0, 0.5, 0.5], [end, change["push"], 0.5, 0.5]]
            if "label" in entry:
                entry["label"] = {**entry["label"], **{key[6:]: v for key, v in change.items()
                                                       if key.startswith("label_")}}
            start = end
            scenes.append(entry)
        w, h = settings["size"]
        spec = {"target_size": f"{w}x{h}", "storyboard": {
                    "size": [w, h], "fit": adjust.get("fit") or settings.get("fit", "contain"), "voice": one("narration"), "output": outputs[0],
                    "scenes": scenes, "captions": doc("timings")["captions"]},
                "instructions": f"Edit the scenes to the narration at {w}x{h}; save the video and its captions."}

    return {"type_": JOB_TYPE[k], "spec": spec, "outputs": outputs, "inputs": inputs,
            "source": {"kind": "production", "production": production, "step": step, "generation": generation}}
