"""The shorts/1 production workflow, end to end, with a fake harness and temporary workspaces."""
from __future__ import annotations

import asyncio
import json
import shlex
import shutil
import sqlite3
import subprocess
import threading
from pathlib import Path

import pytest
from fastmcp import Client

from creaengine import cli, jobs, recovery
from creaengine.adapters.assemble import AssembleAdapter
from creaengine.adapters.base import Adapter, RunResult
from creaengine.adapters.fake import make_png
from creaengine.adapters.manual import ManualAdapter
from creaengine.errors import AbError
from creaengine.registry import Capability, Registry
from creaengine.server import create_server
from creaengine.store import SCHEMA, connect, verify_chain
from creaengine.video import production
from creaengine.worker import Worker
from creaengine.workspaces import add_workspace

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")

SERIES = """
voice = "en-US-AndrewNeural"
size = [180, 320]
target_seconds = 2
brand_references = ["brand-kit/presenter.png"]
[adapters]
voice = "fake"
image = "fake"
clip = "fake"
assemble = "assemble"
[clip]
max_credits = 20
duration = 6
"""
SCRIPT = "Two in the morning. The disk is still full."
TIMINGS = {"captions": [[0.1, 0.9, "Two in the morning."], [1.0, 1.9, "Still full."]]}
STORYBOARD = {"scenes": [{"id": "hook", "until": 1.0, "image_prompt": "an alarm"},
                         {"id": "fix", "image_prompt": "a terminal", "clip": {"prompt": "push in"}}]}
ALL = ["script", "narration", "timings", "storyboard", "image:hook", "image:fix", "clip:fix", "assemble"]


@pytest.fixture(scope="module")
def media(tmp_path_factory):
    d = tmp_path_factory.mktemp("media")
    run = lambda *a: subprocess.run(["ffmpeg", "-v", "error", *map(str, a)], check=True)
    run("-f", "lavfi", "-i", "sine=duration=2", d / "a.mp3")
    run("-f", "lavfi", "-i", "color=c=green:duration=1:size=90x160:rate=10", "-pix_fmt", "yuv420p", d / "a.mp4")
    return {".mp3": (d / "a.mp3").read_bytes(), ".mp4": (d / "a.mp4").read_bytes(),
            ".png": make_png(90, 160)}


class FakeHarness(Adapter):
    """Stands in for the voice tool, the image harness and the clip harness."""
    id, kind = "fake", "fake"

    def __init__(self, media):
        self.media, self.runs, self.behaviour = media, [], {}

    def run(self, ctx):
        step = ctx.job["source"]["step"]
        self.runs.append((ctx.job["source"]["production"], step))
        if step in self.behaviour:
            return RunResult(self.behaviour[step], message="simulated")
        files = []
        for out in ctx.job["outputs"]:
            f = ctx.staging_dir / Path(out).name
            f.write_bytes(self.media[f.suffix])
            files.append(f)
        return RunResult("ok", files=files)


def registry():
    paid = dict(cost="subscription", approval="required", concurrency=10)
    return Registry([Capability("content.write", "manual"), Capability("voice.generate", "fake"),
                     Capability("voice.generate", "manual"), Capability("image.generate", "fake", **paid),
                     Capability("image.generate", "manual"), Capability("video.generate", "fake", **paid),
                     Capability("video.assemble", "assemble")])


class Studio:
    def __init__(self, tmp: Path, media):
        self.ws = tmp / "ws"
        for d in ("assets", "image-requests", "brand-kit", "series"):
            (self.ws / d).mkdir(parents=True)
        (self.ws / "series/devops.toml").write_text(SERIES)
        (self.ws / "brand-kit/presenter.png").write_bytes(make_png(16, 16))
        self.db = tmp / "state" / "agentbridge.db"
        self.registry, self.harness = registry(), FakeHarness(media)
        self.conn = connect(self.db)
        add_workspace(self.conn, self.ws, settle_s=0)

    def create(self, topic="Disk full"):
        pid = production.create(self.conn, self.ws, "devops", topic)
        self.advance(pid)
        return pid

    def advance(self, pid):
        return production.advance(self.conn, pid, registry=self.registry)

    def work(self):
        w = Worker(self.db, self.registry, {"fake": self.harness, "manual": ManualAdapter(),
                                            "assemble": AssembleAdapter()}, grace_s=0.3)
        for _ in range(40):
            if not w.tick()["activity"]:
                return

    def step(self, pid, name):
        production.sync(self.conn, pid)
        return next(s for s in production.status(self.conn, pid)["steps"] if s["step"] == name)

    def states(self, pid):
        production.sync(self.conn, pid)
        return {s["step"]: s["state"] for s in production.status(self.conn, pid)["steps"]}

    def supply(self, job_id, content):
        job = jobs.get_job(self.conn, job_id)
        inbox = self.ws / ".agentbridge/inbox" / job_id
        for out in job["outputs"]:
            data = content if isinstance(content, (str, bytes)) else json.dumps(content)
            (inbox / Path(out).name).write_bytes(data.encode() if isinstance(data, str) else data)

    def drive(self, pid, *, until=None, reject=(), docs=None):
        """Play the owner and the director: approve, hand in manual files, accept."""
        docs = {"script": SCRIPT, "timings": TIMINGS, "storyboard": STORYBOARD, **(docs or {})}
        for _ in range(30):
            self.advance(pid)
            self.work()
            moved = False
            for s in production.advance(self.conn, pid, registry=self.registry)["steps"]:
                if s["step"] == until and s["state"] != "waiting":
                    return
                if s["state"] == "needs_approval":
                    jobs.approve(self.conn, s["job"], registry=self.registry, approved_by="test")
                elif s["state"] == "needs_manual":
                    self.supply(s["job"], docs[s["step"]])
                elif s["state"] == "needs_review":
                    jobs.review(self.conn, s["job"], "reject" if s["step"] in reject else "accept", "n")
                elif s["state"] not in ("queued", "executing", "finishing", "ready"):
                    continue
                moved = True
            if not moved:
                return
        raise AssertionError(self.states(pid))

    def job_count(self):
        return self.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]


@pytest.fixture
def studio(tmp_path, media):
    return Studio(tmp_path, media)


def files_of(studio, pid):
    return {o["path"]: o["sha256"] for s in production.status(studio.conn, pid)["steps"] for o in s["outputs"]}


def test_two_shorts_complete_with_separate_jobs_and_artifacts(studio):
    a, b = studio.create("Disk full"), studio.create("Certificate expired")
    studio.drive(a)
    studio.drive(b)
    for pid in (a, b):
        s = production.status(studio.conn, pid)
        assert s["status"] == "complete" and [r["step"] for r in s["steps"]] != []
        assert sorted(r["step"] for r in s["steps"]) == sorted(ALL)
    jobs_a = {r["job"] for r in production.status(studio.conn, a)["steps"]}
    jobs_b = {r["job"] for r in production.status(studio.conn, b)["steps"]}
    assert not jobs_a & jobs_b and not set(files_of(studio, a)) & set(files_of(studio, b))
    for rel, sha in files_of(studio, a).items():
        assert jobs.sha256_file(studio.ws / rel) == sha
    video = next(p for p in files_of(studio, a) if p.endswith(f"{a}.mp4"))
    assert (studio.ws / video).is_file() and studio.job_count() == 2 * len(ALL)
    history = production.status(studio.conn, a, history=True)
    assert {e["kind"] for e in history["history"]} >= {"created", "scheduled", "review_accepted", "accepted"}
    assert history["settings"]["voice"] == "en-US-AndrewNeural" and len(history["jobs"]) == len(ALL)


def test_creating_grants_no_spending_and_snapshot_is_immutable(studio):
    pid = studio.create()
    studio.drive(pid, until="image:hook")
    assert studio.step(pid, "image:hook")["state"] == "needs_approval"
    studio.work()
    assert not [r for r in studio.harness.runs if r[1].startswith("image")]
    (studio.ws / "series/devops.toml").write_text(SERIES.replace("Andrew", "Ava"))
    assert production.status(studio.conn, pid, history=True)["settings"]["voice"] == "en-US-AndrewNeural"
    with pytest.raises(sqlite3.IntegrityError, match="immutable"):
        studio.conn.execute("UPDATE productions SET topic='x'")


def test_interrupted_production_resumes_without_duplicate_submissions(studio):
    pid = studio.create()
    studio.drive(pid, until="image:hook")
    before = studio.job_count()
    studio.conn.close()                                       # process gone; only the database remains
    studio.conn = connect(studio.db)
    for _ in range(3):
        production.resume(studio.conn, studio.ws, registry=studio.registry)
    assert studio.job_count() == before
    studio.drive(pid)
    assert production.status(studio.conn, pid)["status"] == "complete"
    assert studio.job_count() == len(ALL) and len(studio.harness.runs) == len(set(studio.harness.runs))


def test_concurrent_coordinators_schedule_each_step_once(studio):
    pid = studio.create()
    studio.drive(pid, until="storyboard")
    studio.work()
    sb = studio.step(pid, "storyboard")
    studio.supply(sb["job"], STORYBOARD)
    studio.work()
    jobs.review(studio.conn, sb["job"], "accept", "")
    studio.work()                                              # promoted; two image steps now eligible
    before, errors = studio.job_count(), []
    gate = threading.Barrier(6)

    def tick():
        conn = connect(studio.db)
        try:
            gate.wait()
            production.advance(conn, pid, registry=studio.registry)
        except Exception as e:                                 # pragma: no cover - reported below
            errors.append(e)
        finally:
            conn.close()

    threads = [threading.Thread(target=tick) for _ in range(6)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert not errors and studio.job_count() == before + 2


def test_failed_downstream_step_keeps_accepted_work_and_is_not_retried(studio):
    studio.harness.behaviour["clip:fix"] = "terminal"
    pid = studio.create()
    studio.drive(pid)
    assert studio.step(pid, "clip:fix")["state"] == "failed" and studio.states(pid)["assemble"] == "waiting"
    kept, count, runs = files_of(studio, pid), studio.job_count(), len(studio.harness.runs)
    for _ in range(3):
        studio.advance(pid)
        studio.work()
    assert (studio.job_count(), len(studio.harness.runs)) == (count, runs)    # nothing retried by itself
    del studio.harness.behaviour["clip:fix"]
    production.rebuild(studio.conn, pid, ["clip:fix"])
    studio.advance(pid)
    assert studio.step(pid, "clip:fix")["state"] == "needs_approval"          # fresh approval
    studio.drive(pid)
    assert production.status(studio.conn, pid)["status"] == "complete"
    assert kept.items() <= files_of(studio, pid).items()
    assert studio.job_count() == count + 2                                    # the clip and assemble only


def test_rejection_blocks_dependent_steps(studio):
    pid = studio.create()
    studio.drive(pid, reject=("narration",))
    states = studio.states(pid)
    assert states["script"] == "accepted" and states["narration"] == "rejected"
    assert {states[s] for s in ("timings", "storyboard", "assemble")} == {"waiting"}
    status = production.status(studio.conn, pid, history=True)
    assert status["next"]["step"] == "narration" and "rebuild" in status["next"]["action"]
    assert "review_rejected" in {e["kind"] for e in status["history"]}


def test_invalid_handoff_fails_validation_before_review(studio):
    pid = studio.create()
    studio.drive(pid, docs={"timings": {"captions": [[2.0, 1.0, "backwards"]]}})
    assert studio.states(pid)["timings"] == "failed" and studio.states(pid)["storyboard"] == "waiting"


def test_upstream_replacement_marks_dependents_stale_until_explicit_rebuild(studio):
    pid = studio.create()
    studio.drive(pid)
    old = files_of(studio, pid)
    count = studio.job_count()
    production.rebuild(studio.conn, pid, ["image:fix"])
    states = studio.states(pid)
    assert states["clip:fix"] == "stale" and states["assemble"] == "stale"
    assert states["image:hook"] == "accepted" and states["narration"] == "accepted"
    studio.drive(pid)                                          # new picture accepted
    states = studio.states(pid)
    assert states["image:fix"] == "accepted" and states["clip:fix"] == "stale" == states["assemble"]
    assert studio.job_count() == count + 1                     # stale work is not rebuilt by itself
    production.rebuild(studio.conn, pid, stale=True)
    studio.advance(pid)
    assert studio.step(pid, "clip:fix")["state"] == "needs_approval"
    studio.drive(pid)
    assert production.status(studio.conn, pid)["status"] == "complete"
    new = files_of(studio, pid)
    assert all(jobs.sha256_file(studio.ws / p) == s for p, s in old.items())   # superseded files retained
    assert any("/image-fix/g2/" in p for p in new) and any("/image-fix/g1/" in p for p in old)


def test_unstarted_stale_job_is_cancelled_so_it_cannot_be_approved(studio):
    pid = studio.create()
    studio.drive(pid, until="image:hook")
    old = studio.step(pid, "image:hook")["job"]
    production.rebuild(studio.conn, pid, ["storyboard"])
    assert jobs.get_job(studio.conn, old)["state"] == "cancelled"
    with pytest.raises(AbError):
        jobs.approve(studio.conn, old, registry=studio.registry, approved_by="test")


def test_outcome_unknown_blocks_and_follows_recovery_rules(studio):
    studio.harness.behaviour["image:fix"] = "unknown"
    pid = studio.create()
    studio.drive(pid)
    step = studio.step(pid, "image:fix")
    assert step["state"] == "outcome_unknown" and "recover" in step["action"]
    assert studio.states(pid)["clip:fix"] == "waiting"
    runs = len(studio.harness.runs)
    with pytest.raises(AbError, match="outcome_unknown"):
        production.rebuild(studio.conn, pid, ["image:fix"])
    with pytest.raises(AbError, match="outcome_unknown|cannot be rebuilt"):
        production.rebuild(studio.conn, pid, ["image:fix"], manual=True)
    studio.advance(pid)
    studio.work()
    assert len(studio.harness.runs) == runs
    recovery.abandon(studio.conn, step["job"], by="test")
    production.rebuild(studio.conn, pid, ["image:fix"], manual=True)
    studio.advance(pid)
    studio.work()
    assert studio.step(pid, "image:fix")["state"] == "needs_manual"            # manual completion route


def test_changed_accepted_file_and_existing_output_block_without_overwrite(studio):
    pid = studio.create()
    studio.drive(pid, until="timings")
    script = studio.ws / studio.step(pid, "script")["outputs"][0]["path"]
    original = script.read_bytes()
    script.write_text("edited behind our back")
    assert studio.step(pid, "script")["state"] == "blocked"
    script.write_bytes(original)
    assert studio.step(pid, "script")["state"] == "accepted"

    other = studio.create("two")
    studio.drive(other, until="narration")
    squat = studio.ws / "assets/shorts" / other / "narration/g2/narration.mp3"
    studio.work()
    jobs.review(studio.conn, studio.step(other, "narration")["job"], "reject", "")
    squat.parent.mkdir(parents=True)
    squat.write_text("mine")
    production.rebuild(studio.conn, other, ["narration"])
    studio.advance(other)
    step = studio.step(other, "narration")
    assert step["state"] == "blocked" and "E_OUTPUT_EXISTS" in step["reason"] and squat.read_text() == "mine"


def test_runtime_state_survives_the_migration(tmp_path, media):
    db = tmp_path / "state" / "agentbridge.db"
    db.parent.mkdir()
    old = sqlite3.connect(db)                                  # a database from before this milestone
    old.executescript(SCHEMA)
    old.close()
    ws = tmp_path / "old-ws"
    (ws / "assets").mkdir(parents=True)
    conn = connect(db)
    add_workspace(conn, ws, settle_s=0)
    paid = Registry([Capability("image.generate", "fake", cost="subscription", approval="required")])
    from creaengine.workspaces import get_workspace
    job, _ = jobs.submit(conn, registry=paid, ws=get_workspace(conn, ws), type_="image", spec={},
                         outputs=["assets/a.png"])
    jobs.approve(conn, job["id"], registry=paid, approved_by="owner")
    dump = lambda: {t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t} ORDER BY 1")]
                    for t in ("workspaces", "jobs", "attempts", "approvals", "artifacts", "job_events")}
    before = dump()
    production.ensure_schema(conn)
    production.ensure_schema(conn)
    assert dump() == before and verify_chain(conn) == (True, None)
    assert conn.execute("SELECT version FROM schema_versions WHERE component='video.production'").fetchone()[0] == 1


def test_production_over_mcp_is_scoped_and_survives_disconnect(studio, tmp_path):
    def call(workspace, tool, args):
        async def go():
            async with Client(create_server(studio.db, workspace, studio.registry)) as c:
                r = await c.call_tool(tool, args)
                return json.loads(r.content[0].text)
        return asyncio.run(go())

    made = call(studio.ws, "create_production", {"series": "devops", "topic": "Disk full"})
    assert [s["step"] for s in made["scheduled"]] == ["script"]
    again = call(studio.ws, "advance_production", {"id": made["id"]})          # new server instance
    assert again["scheduled"] == [] and studio.job_count() == 1
    other = tmp_path / "other"
    (other / "assets").mkdir(parents=True)
    add_workspace(studio.conn, other)
    for tool in ("get_production", "advance_production"):
        with pytest.raises(Exception, match="E_NOT_FOUND"):
            call(other, tool, {"id": made["id"]})


def test_cli_create_status_advance_resume(tmp_path, media, capsys):
    studio = Studio(tmp_path, media)                           # default registry: everything manual
    (studio.ws / "series/plain.toml").write_text("size = [180, 320]\n")
    base = ["--state-dir", str(studio.db.parent), "production"]

    def run(*a):
        assert cli.main(base + list(a)) == 0
        return json.loads(capsys.readouterr().out)

    made = run("create", "Disk full", "--workspace", str(studio.ws), "--series", "plain")
    assert made["status"] == "queued" and made["next"]["step"] == "script"
    assert run("advance", made["id"])["scheduled"] == []
    assert run("status", "--workspace", str(studio.ws))[0]["id"] == made["id"]
    assert run("resume", "--workspace", str(studio.ws))[0]["scheduled"] == []
    assert "staging" not in json.dumps(run("status", made["id"]))


def test_suggested_commands_keep_the_state_dir(tmp_path, media, capsys):
    studio = Studio(tmp_path / "with space", media)
    pid = studio.create()
    prefix = f"crea --state-dir '{studio.db.parent.resolve()}' "
    assert f"`{prefix}worker --once`" in production.status(studio.conn, pid)["next"]["action"]
    studio.work()
    studio.supply(studio.step(pid, "script")["job"], SCRIPT)
    studio.work()
    action = studio.step(pid, "script")["action"]
    job = studio.step(pid, "script")["job"]
    assert action == f"`{prefix}review {job} accept` or `{prefix}review {job} reject`"
    command = shlex.split(action.split("`")[1])                 # the suggested command really runs
    assert cli.main(command[1:]) == 0 and jobs.get_job(studio.conn, job)["state"] == "promoting"
    assert studio.db.name == "agentbridge.db"


def test_build_adjustment_changes_only_the_video(studio):
    pid = studio.create()
    studio.drive(pid)
    with pytest.raises(AbError, match="already has a build job"):
        production.adjust(studio.conn, pid, fit="extend")
    production.rebuild(studio.conn, pid, ["assemble"])
    before = files_of(studio, pid)
    with pytest.raises(AbError):
        production.adjust(studio.conn, pid, clips={"nope": {"trim": 1}})
    production.adjust(studio.conn, pid, fit="extend", clips={"fix": {"trim": 0.5, "speed": 0.8}})
    with pytest.raises(AbError):
        production.adjust(studio.conn, pid, scenes={"fix": {"push": 0.5}})
    production.adjust(studio.conn, pid, scenes={"fix": {"push": 1.04, "label_y": 0.28}})
    assert files_of(studio, pid) == before                      # nothing accepted was touched or made stale
    studio.advance(pid)
    spec = jobs.get_job(studio.conn, studio.step(pid, "assemble")["job"])["spec"]["storyboard"]
    assert spec["fit"] == "extend" and spec["scenes"][1]["trim"] == 0.5 and spec["scenes"][1]["speed"] == 0.8
    assert [k[1] for k in spec["scenes"][1]["camera"]] == [1.0, 1.04]
    studio.drive(pid)
    assert production.status(studio.conn, pid)["status"] == "complete"
