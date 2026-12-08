"""The build-video step: storyboard in, mp4 + srt out, all local."""
from __future__ import annotations

import json
import shutil
import subprocess

import pytest
from PIL import Image

from creaengine import cli, jobs, service
from creaengine.registry import Registry
from creaengine.store import connect
from creaengine.worker import Worker
from creaengine.workspaces import add_workspace

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")

OUTPUTS = ["assets/video/s.mp4", "assets/video/s.srt"]


def ffmpeg(*a):
    subprocess.run(["ffmpeg", "-v", "error", *map(str, a)], check=True)


def board(**over):
    b = {"size": [180, 320], "voice": "assets/voice.mp3", "output": "assets/video/s.mp4",
         "scenes": [
             {"source": "assets/red.png", "until": 0.5, "camera": [[0, 1, 0.5, 0.5], [0.5, 1.5, 0.4, 0.4]],
              "label": {"text": "STILL 100%", "style": "alert", "from": 0.1}},
             {"source": "assets/clip.mp4", "until": 1.5, "trim": 0.4, "speed": 0.8,
              "pulses": [[0.2, 0.2], [0.8, 0.4]]},
             {"source": "assets/blue.png", "label": {"text": "$ lsof +L1", "style": "code", "from": 1.6}}],
         "captions": [[0.1, 0.9, "Two in the morning."], [1.0, 1.9, "Still full."]]}
    b.update(over)
    return b


@pytest.fixture
def env(tmp_path):
    root = tmp_path / "ws"
    (root / "assets").mkdir(parents=True)
    Image.new("RGB", (90, 160), (200, 0, 0)).save(root / "assets/red.png")
    Image.new("RGB", (90, 160), (0, 0, 200)).save(root / "assets/blue.png")
    ffmpeg("-f", "lavfi", "-i", "color=c=green:duration=1:size=90x160:rate=10", "-pix_fmt", "yuv420p",
           root / "assets/clip.mp4")
    ffmpeg("-f", "lavfi", "-i", "sine=duration=2", root / "assets/voice.mp3")
    db = tmp_path / "state" / "ab.db"
    conn = connect(db)
    add_workspace(conn, root, settle_s=0)
    cfg = tmp_path / "capabilities.toml"
    cfg.write_text('[[capability]]\nid="video.assemble"\nadapter="assemble"\n')
    reg = Registry.load(cfg)
    return root, db, conn, reg


def submit(env, b):
    root, _, conn, reg = env
    (root / "board.json").write_text(json.dumps(b))
    return service.submit_storyboard(conn, reg, root, "board.json")["job"]


def run(env, job):
    _, db, conn, reg = env
    w = Worker(db, reg, cli._adapters(db.parent, registry=reg))
    w.tick()
    w.tick()
    return jobs.get_job(conn, job["id"])


def pixel(path, t):
    raw = subprocess.run(["ffmpeg", "-v", "error", "-ss", str(t), "-i", str(path), "-frames:v", "1",
                          "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], capture_output=True, check=True).stdout
    return tuple(raw[(250 * 180 + 90) * 3:][:3])


def test_storyboard_becomes_video_and_captions_awaiting_review(env):
    job = submit(env, board())
    assert job["state"] == "queued" and job["outputs"] == OUTPUTS
    assert set(job["inputs"]) == {"board.json", "assets/red.png", "assets/blue.png",
                                  "assets/clip.mp4", "assets/voice.mp3"}
    job = run(env, job)
    assert job["state"] == "awaiting_review", job["error"]
    arts = {a["output_rel"]: a for a in job["artifacts"]}
    video = arts[OUTPUTS[0]]
    assert (video["width"], video["height"]) == (180, 320)
    duration = json.loads(video["validation_json"])["facts"]["duration_s"]
    assert abs(duration - 2.0) < 0.15
    r, g, b = pixel(video["staged_path"], 0.25)
    assert r > 150 and g < 60 and b < 60
    r, g, b = pixel(video["staged_path"], 1.3)          # clip trimmed at 0.4 s, then its last frame held
    assert g > 80 and r < 60 and b < 60
    r, g, b = pixel(video["staged_path"], 1.8)
    assert b > 150 and r < 60
    srt = open(arts[OUTPUTS[1]]["staged_path"]).read()
    assert "00:00:00,100 --> 00:00:00,900\nTwo in the morning." in srt


def test_changed_source_after_submit_is_refused(env):
    job = submit(env, board())
    Image.new("RGB", (90, 160), (1, 1, 1)).save(env[0] / "assets/red.png")
    job = run(env, job)
    assert job["state"] == "cancelled" and not job["artifacts"]      # the worker refuses before building


@pytest.mark.parametrize("bad", [
    {"scenes": []},
    {"voice": "../outside.mp3"},
    {"output": "assets/video/s.mov"},
    {"scenes": [{"source": "assets/missing.png"}]},
    {"scenes": [{"source": "assets/red.png", "until": 1.5}, {"source": "assets/red.png", "until": 1.0},
                {"source": "assets/red.png"}]},
])
def test_bad_storyboard_is_rejected_at_submit(env, bad):
    from creaengine.errors import AbError
    with pytest.raises(AbError):
        submit(env, board(**bad))


@pytest.mark.parametrize("data", [b"", b"just words\n"])
def test_broken_srt_fails_validation(tmp_path, data):
    from creaengine.validate import validate_artifact
    p = tmp_path / "a.srt"
    p.write_bytes(data)
    assert not validate_artifact(p, output_rel="a/a.srt", size=None, alpha=False, max_bytes=1000).ok


def _frame(path, t, tmp_path):
    out = tmp_path / f"frame{t}.png"
    ffmpeg("-y", "-ss", t, "-i", path, "-frames:v", "1", out)
    return Image.open(out).convert("RGB")


@pytest.mark.parametrize("fit", [None, "contain", "cover"])
def test_wide_stills_and_clips_are_never_stretched(env, tmp_path, fit):
    """A square on a 2:1 source must stay square in the 9:16 frame."""
    from PIL import ImageDraw
    root, db, conn, reg = env
    wide = Image.new("RGB", (320, 160), (200, 0, 0))
    ImageDraw.Draw(wide).rectangle([130, 50, 189, 109], fill=(255, 255, 255))       # 60x60, centred
    wide.save(root / "assets/wide.png")
    ffmpeg("-loop", "1", "-i", root / "assets/wide.png", "-t", "1", "-r", "10", "-pix_fmt", "yuv420p",
           root / "assets/wide.mp4")
    b = board(scenes=[{"source": "assets/wide.png", "until": 1.0}, {"source": "assets/wide.mp4"}], captions=[])
    if fit:
        b["fit"] = fit
    job = submit(env, b)
    w = Worker(db, reg, {"assemble": __import__("creaengine.adapters.assemble", fromlist=["x"]).AssembleAdapter()})
    for _ in range(6):
        w.tick()
    staged = next(a for a in jobs.get_job(conn, job["id"])["artifacts"] if a["output_rel"].endswith(".mp4"))
    for t in ("0.5", "1.5"):                                    # the still, then the clip
        frame = _frame(staged["staged_path"], t, tmp_path)
        white = frame.point(lambda v: 255 if v > 180 else 0).convert("L").point(lambda v: 255 if v == 255 else 0)
        left, top, right, bottom = white.getbbox()
        assert abs((right - left) - (bottom - top)) <= 4, (t, white.getbbox())
        corner = frame.getpixel((5, 5))
        if fit == "cover":
            assert corner[0] > 150                              # filled with picture
        else:
            assert max(corner) < 30                             # black bar


def test_unknown_fit_is_refused(env):
    with pytest.raises(Exception, match="fit"):
        submit(env, board(fit="stretch"))


def test_extend_grows_the_plain_edge_and_keeps_a_cut_off_subject_on_its_side():
    from PIL import ImageDraw
    from creaengine.adapters.assemble import _extend_still
    art = Image.new("RGB", (100, 140), (220, 240, 255))
    ImageDraw.Draw(art).rectangle([25, 80, 74, 139], fill=(20, 40, 90))      # subject cut off at the bottom
    out = _extend_still(art, (180, 320))                                     # scaled to 180x252, 68 spare
    assert out.size == (180, 320)
    assert out.getpixel((5, 5))[2] > 230                                     # background grown on top
    assert out.getpixel((90, 319)) == (20, 40, 90)                           # subject still at the bottom
    busy = Image.new("RGB", (100, 100))
    busy.putdata([((x * 53) % 256, (y * 97) % 256, 0) for y in range(100) for x in range(100)])
    assert _extend_still(busy, (180, 320)).getpixel((90, 2)) == (0, 0, 0)    # no plain edge: black bars
