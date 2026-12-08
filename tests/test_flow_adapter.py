"""Flow adapter against a fake stdio MCP server: no browser, no network, no credits."""
from __future__ import annotations

import json
import shutil
import subprocess
import sys

import pytest

from creaengine import cli, jobs, service
from creaengine.registry import Capability, Registry
from creaengine.store import connect
from creaengine.worker import Worker
from creaengine.workspaces import add_workspace

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")

FAKE = '''
import json, os, pathlib, shutil
from fastmcp import FastMCP
here = pathlib.Path(__file__)
mode = here.with_suffix(".mode").read_text()
mcp = FastMCP("fake-flow")

@mcp.tool
def flow_generate(project: str, scenes: list[dict]) -> str:
    here.with_suffix(".calls").open("a").write(json.dumps(scenes) + "\\n")
    return json.dumps({"jobs": [{"id": "fj1", "status": "queued"}]})

@mcp.tool
def flow_wait(job_ids: list[str] | None = None, timeout_seconds: int = 40) -> str:
    out = pathlib.Path(os.environ["FLOW_MCP_OUTPUT"]); out.mkdir(parents=True, exist_ok=True)
    job = {"id": "fj1", "status": "done", "files": [], "credits": 18}
    if mode == "failed":
        job.update(status="failed", error="Flow says no")
    elif mode in ("png", "jpg"):
        shutil.copy(here.with_name("picture." + mode), out / ("scene-01." + mode))
        job.update(files=[str(out / ("scene-01." + mode))], credits=0)
    else:
        for i in range(2 if mode == "two" else 1):
            shutil.copy(here.with_name("clip.mp4"), out / f"scene-0{i+1}.mp4")
            job["files"].append(str(out / f"scene-0{i+1}.mp4"))
    return json.dumps({"finished": True, "jobs": [job]})

mcp.run()
'''


@pytest.fixture
def fake(tmp_path):
    d = tmp_path / "bin"
    d.mkdir()
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=duration=1:size=90x160:rate=10",
                    "-pix_fmt", "yuv420p", str(d / "clip.mp4")], check=True)
    f = d / "server.py"
    f.write_text(FAKE)
    f.with_suffix(".mode").write_text("ok")
    return f


def registry(fake):
    cfg = fake.parent / "capabilities.toml"
    cfg.write_text('[[capability]]\nid="video.generate"\nadapter="flow-mcp"\ncost="subscription"\n'
                   f'approval="required"\ntimeout_s=60\n[capability.options]\ncommand="{sys.executable}"\n'
                   f'server="{fake}"\n')
    return Registry.load(cfg)


def drive(tmp_path, fake, spec, *, approve=True):
    root = tmp_path / "ws"
    (root / "assets").mkdir(parents=True)
    (root / "assets/start.png").write_bytes(b"png-bytes")
    db = tmp_path / "state" / "ab.db"
    conn = connect(db)
    add_workspace(conn, root, settle_s=0)
    reg = registry(fake)
    job = service.submit_job(conn, reg, root, "video", spec, ["assets/video/clip.mp4"])["job"]
    if approve:
        jobs.approve(conn, job["id"], registry=reg, approved_by="test", ttl_s=60)
    w = Worker(db, reg, cli._adapters(db.parent, registry=reg))
    w.tick()
    w.tick()
    return jobs.get_job(conn, job["id"])


def calls(fake):
    p = fake.with_suffix(".calls")
    return [json.loads(line) for line in p.read_text().splitlines()] if p.exists() else []


SPEC = {"prompt": "the string pulses", "first_frame": "assets/start.png", "duration": 6,
        "aspect_ratio": "9:16", "max_credits": 25}


def test_flow_must_be_approval_gated():
    with pytest.raises(ValueError):
        Capability(id="video.generate", adapter="flow-mcp")


def test_unapproved_job_never_reaches_flow(tmp_path, fake):
    assert drive(tmp_path, fake, SPEC, approve=False)["state"] == "awaiting_approval"
    assert calls(fake) == []


def test_clip_reaches_review_with_retries_off_and_credit_cap(tmp_path, fake):
    job = drive(tmp_path, fake, SPEC)
    assert job["state"] == "awaiting_review", job
    (scenes,) = calls(fake)
    assert len(scenes) == 1
    s = scenes[0]
    assert (s["retries"], s["max_credits"], s["variants"], s["duration"]) == (0, 25, 1, 6)
    assert s["first_frame"].endswith("ws/assets/start.png")
    art = job["artifacts"][0]
    assert (art["mime"], art["width"], art["height"]) == ("video/mp4", 90, 160)


@pytest.mark.parametrize("bad", [{"prompt": ""}, {"max_credits": None}, {"max_credits": 0},
                                 {"first_frame": "../outside.png"}, {"first_frame": "assets/missing.png"}])
def test_bad_spec_spends_nothing(tmp_path, fake, bad):
    assert drive(tmp_path, fake, {**SPEC, **bad})["state"] == "failed"
    assert calls(fake) == []


@pytest.mark.parametrize("mode", ["failed", "two"])
def test_unclear_result_is_outcome_unknown_without_retry(tmp_path, fake, mode):
    fake.with_suffix(".mode").write_text(mode)
    job = drive(tmp_path, fake, SPEC)
    assert job["state"] == "outcome_unknown"
    assert len(calls(fake)) == 1
    if mode == "failed":                       # the owner sees what Flow said
        assert "Flow says no" in job["attempts"][-1]["result_json"]


def test_changed_first_frame_is_refused(tmp_path, fake):
    from creaengine.adapters.base import RunContext
    from creaengine.adapters.flow import FlowMcpAdapter
    (tmp_path / "start.png").write_bytes(b"new bytes")
    ctx = RunContext(job={"spec": {**SPEC, "first_frame": "start.png"}, "inputs": {"start.png": "0" * 64}},
                     attempt={"n": 1}, staging_dir=tmp_path, workspace=tmp_path, deadline=0,
                     cancel_event=None, report_thread_ref=None)
    result = FlowMcpAdapter("x", "y").run(ctx)
    assert result.status == "terminal" and "E_INPUT_CHANGED" in result.message


def test_mp4_with_svg_text_in_its_metadata_is_still_a_video(tmp_path, fake):
    from creaengine.validate import validate_artifact
    p = tmp_path / "c.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-i", str(fake.with_name("clip.mp4")), "-c", "copy",
                    "-movflags", "+faststart", "-metadata", "comment=<svg x>", str(p)], check=True)
    assert b"<svg " in p.read_bytes()[:65536]
    v = validate_artifact(p, output_rel="a/c.mp4", size=None, alpha=False, max_bytes=10**7)
    assert v.ok, v.failures


# ---------------------------------------------------------------- pictures (Nano Banana through Flow)

PICTURE = {"prompt": "a green container", "references": ["assets/start.png"], "aspect_ratio": "9:16"}


def picture(tmp_path, fake, spec):
    cfg = fake.parent / "capabilities.toml"
    registry(fake)
    cfg.write_text(cfg.read_text().replace('id="video.generate"', 'id="image.generate"'))
    reg = Registry.load(cfg)
    root = tmp_path / "ws"
    (root / "assets").mkdir(parents=True)
    for n in range(4):
        (root / f"assets/ref{n}.png").write_bytes(b"png-bytes")
    (root / "assets/start.png").write_bytes(b"png-bytes")
    db = tmp_path / "state" / "ab.db"
    conn = connect(db)
    add_workspace(conn, root, settle_s=0)
    job = service.submit_job(conn, reg, root, "image", spec, ["assets/images/scene.png"])["job"]
    jobs.approve(conn, job["id"], registry=reg, approved_by="test", ttl_s=60)
    w = Worker(db, reg, cli._adapters(db.parent, registry=reg))
    w.tick()
    w.tick()
    return jobs.get_job(conn, job["id"])


@pytest.mark.parametrize("made", ["png", "jpg"])
def test_picture_is_capped_at_zero_credits_and_saved_as_png_at_the_same_size(tmp_path, fake, made):
    from PIL import Image
    Image.new("RGB", (90, 160), "green").save(fake.with_name(f"picture.{made}"))
    fake.with_suffix(".mode").write_text(made)
    job = picture(tmp_path, fake, PICTURE)
    assert job["state"] == "awaiting_review", job
    ((s,),) = calls(fake)
    assert (s["type"], s["max_credits"], s["retries"], s["variants"], s["aspect_ratio"]) == ("image", 0, 0, 1, "9:16")
    assert [p.split("/ws/")[1] for p in s["reference_images"]] == ["assets/start.png"]
    assert "first_frame" not in s
    art = job["artifacts"][0]
    assert (art["mime"], art["width"], art["height"]) == ("image/png", 90, 160)


@pytest.mark.parametrize("bad", [{"references": [f"assets/ref{n}.png" for n in range(4)]},
                                 {"references": ["assets/missing.png"]}, {"max_credits": -1}])
def test_bad_picture_spec_never_reaches_flow(tmp_path, fake, bad):
    assert picture(tmp_path, fake, {**PICTURE, **bad})["state"] == "failed"
    assert calls(fake) == []


def test_series_with_flow_pictures_allows_only_three_references(tmp_path):
    from creaengine.errors import AbError
    from creaengine.video.series import load_series
    from creaengine.workspaces import get_workspace
    root = tmp_path / "ws"
    for d in ("assets", "series", "brand-kit"):
        (root / d).mkdir(parents=True)
    for n in range(4):
        (root / f"brand-kit/{n}.png").write_bytes(b"x")
    conn = connect(tmp_path / "ab.db")
    add_workspace(conn, root, settle_s=0)
    refs = ", ".join(f'"brand-kit/{n}.png"' for n in range(4))
    (root / "series/s.toml").write_text(f'brand_references = [{refs}]\n[adapters]\nimage = "flow-mcp"\n')
    with pytest.raises(AbError, match="at most 3"):
        load_series(get_workspace(conn, str(root.resolve())), "s")
