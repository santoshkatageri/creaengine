"""Edge TTS voice adapter, tested with a fake interpreter: no network."""
from __future__ import annotations

import shutil
import subprocess
import sys
import threading
import time

import pytest

from creaengine import cli, service
from creaengine.adapters.base import RunContext
from creaengine.adapters.edge_tts import EdgeTtsAdapter
from creaengine.registry import Registry
from creaengine.store import connect
from creaengine.validate import validate_artifact
from creaengine.worker import Worker
from creaengine.workspaces import add_workspace

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")

FAKE = """#!{python}
import sys, time, shutil, pathlib
here = pathlib.Path(__file__)
a = sys.argv[1:]
here.with_suffix(".calls").open("a").write(repr(a) + "\\n")
mode = here.with_suffix(".mode").read_text()
if mode == "fail": sys.exit(1)
if mode == "sleep": time.sleep(60)
out = a[a.index("--write-media") + 1]
text = pathlib.Path(a[a.index("--file") + 1]).read_text()
here.with_suffix(".text").write_text(text)
shutil.copy(here.with_name("tone.mp3"), out)
"""


@pytest.fixture
def fake(tmp_path):
    d = tmp_path / "bin"
    d.mkdir()
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=duration=1",
                    str(d / "tone.mp3")], check=True)
    f = d / "py"
    f.write_text(FAKE.format(python=sys.executable))
    f.chmod(0o755)
    f.with_suffix(".mode").write_text("ok")
    return f


def registry(fake):
    cfg = fake.parent / "capabilities.toml"
    cfg.write_text('[[capability]]\nid="voice.generate"\nadapter="edge-tts"\n'
                   f'[capability.options]\npython="{fake}"\n')
    return Registry.load(cfg)


def drive(tmp_path, fake, spec):
    root = tmp_path / "ws"
    root.mkdir()
    db = tmp_path / "state" / "ab.db"
    conn = connect(db)
    add_workspace(conn, root, settle_s=0)
    reg = registry(fake)
    job = service.submit_job(conn, reg, root, "voice", spec, ["assets/audio/line.mp3"])["job"]
    w = Worker(db, reg, cli._adapters(db.parent, registry=reg))
    w.tick()
    w.tick()
    return conn, job, service.jobs.get_job(conn, job["id"])


def test_free_voice_job_reaches_review_with_andrew(tmp_path, fake):
    _, submitted, job = drive(tmp_path, fake, {"text": "Your disk is full."})
    assert submitted["state"] == "queued"
    assert job["state"] == "awaiting_review"
    assert fake.with_suffix(".text").read_text() == "Your disk is full."
    call = fake.with_suffix(".calls").read_text()
    assert "en-US-AndrewNeural" in call and "--rate=+0%" in call and "--pitch=+0Hz" in call
    assert job["artifacts"][0]["mime"] == "audio/mpeg"


@pytest.mark.parametrize("spec", [{}, {"text": "   "}])
def test_no_text_fails_without_calling_the_voice(tmp_path, fake, spec):
    _, _, job = drive(tmp_path, fake, spec)
    assert job["state"] == "failed"
    assert not fake.with_suffix(".calls").exists()


def test_voice_failure_is_not_a_success(tmp_path, fake):
    fake.with_suffix(".mode").write_text("fail")
    _, _, job = drive(tmp_path, fake, {"text": "hi"})
    assert job["state"] != "awaiting_review"
    assert not job["artifacts"]


def test_cancel_stops_the_voice_process(tmp_path, fake):
    fake.with_suffix(".mode").write_text("sleep")
    cancel = threading.Event()
    staging = tmp_path / "s"
    staging.mkdir()
    ctx = RunContext(job={"spec": {"text": "hi"}, "outputs": ["a/line.mp3"]}, attempt={"n": 1},
                     staging_dir=staging, workspace=tmp_path, deadline=time.time() + 30,
                     cancel_event=cancel, report_thread_ref=lambda r: None)
    threading.Timer(0.5, cancel.set).start()
    started = time.time()
    assert EdgeTtsAdapter(python=str(fake)).run(ctx).status == "cancelled"
    assert time.time() - started < 10


@pytest.mark.parametrize("data", [b"not audio at all", b"ID3\x04\x00\x00\x00\x00\x00\x00garbage"])
def test_broken_mp3_fails_validation(tmp_path, data):
    p = tmp_path / "x.mp3"
    p.write_bytes(data)
    assert not validate_artifact(p, output_rel="a/x.mp3", size=None, alpha=False, max_bytes=10**7).ok
