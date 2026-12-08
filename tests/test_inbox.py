"""`crea inbox`: one screen for everything that is waiting on the owner."""
from __future__ import annotations

import shutil

import pytest

from creaengine import inbox, jobs, recovery
from creaengine.adapters.assemble import AssembleAdapter
from creaengine.adapters.manual import ManualAdapter
from creaengine.video import production
from helpers import Env
from test_production import SCRIPT, Studio, media  # noqa: F401  (media is a fixture)

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")


@pytest.fixture
def studio(tmp_path, media):  # noqa: F811
    return Studio(tmp_path, media)


def items(studio):
    return inbox.collect(studio.conn, studio.registry)


def only(studio, kind):
    found = [i for i in items(studio) if i.kind == kind]
    assert len(found) == 1, [(i.kind, i.title) for i in items(studio)]
    return found[0]


def talk(studio, *answers):
    """Run the interactive inbox with scripted keystrokes; returns everything printed."""
    said, queue = [], list(answers)
    adapters = {"fake": studio.harness, "manual": ManualAdapter(), "assemble": AssembleAdapter()}
    inbox.interact(studio.conn, studio.registry, adapters, by="tty:test",
                   ask=lambda prompt: (said.append(prompt), queue.pop(0))[1], say=said.append,
                   opener=lambda p: said.append(f"OPEN {p}"))
    assert not queue, queue
    return "\n".join(said)


def text(item):
    return "\n".join([item.title, *item.lines])


def test_manual_review_and_names_instead_of_job_ids(studio):
    pid = studio.create("Disk full")
    assert [i.kind for i in items(studio)] == ["queued", "summary"]
    talk(studio, "c", "q")                                       # the worker writes the task packet
    need = only(studio, "manual")
    assert "Disk full" in need.title and "script" in need.title
    assert "script.txt" in text(need) and f".agentbridge/inbox/{need.job_id}" in text(need)
    assert need.job_id not in need.title
    studio.supply(need.job_id, SCRIPT)
    talk(studio, "c", "q")
    review = only(studio, "review")
    assert "Two in the morning" in text(review) and [k for k, _ in review.actions] == ["k", "x", "o"]
    out = talk(studio, "1", "k", "q")
    assert "Accept output" in out and "Approve execution" not in out
    assert studio.states(pid)["script"] == "accepted"            # saved straight away


def test_approval_shows_tool_usage_and_outputs_and_does_not_run_or_accept(studio):
    pid = studio.create()
    studio.drive(pid, until="image:hook")
    waiting = [i for i in items(studio) if i.kind == "approval"]
    first = waiting[0]
    assert "fake" in text(first) and "subscription" in text(first) and "hook.png" in text(first)
    runs = len(studio.harness.runs)
    out = talk(studio, "1", "e", "q")                            # no code to type
    assert "Approve execution" in out and "Accept output" not in out
    assert len(studio.harness.runs) == runs                      # approving is not running
    row = studio.conn.execute("SELECT * FROM approvals WHERE job_id=?", (first.job_id,)).fetchone()
    assert row["job_hash"] == jobs.get_job(studio.conn, first.job_id)["job_hash"] and row["used_attempt_id"] is None
    assert row["expires_at"] - row["created_at"] == 86400
    queued = next(i for i in items(studio) if i.job_id == first.job_id)
    assert queued.kind == "queued" and "approved" in text(queued)
    talk(studio, "c", "q")
    assert next(i for i in items(studio) if i.job_id == first.job_id).kind == "review"


def test_statuses_tell_waiting_queued_and_executing_apart(studio):
    pid = studio.create()
    states = studio.states(pid)
    assert states["script"] == "queued" and states["narration"] == "waiting"
    claim = jobs.claim_next(studio.conn, registry=studio.registry, worker_id="w", lease_s=60)
    jobs.start_attempt(studio.conn, claim["attempt"]["id"], staging_dir=str(studio.ws))
    assert studio.states(pid)["script"] == "executing" and only(studio, "executing")
    studio.conn.execute("UPDATE attempts SET lease_expires=0")
    assert "stopped responding" in text(only(studio, "interrupted"))
    assert "waiting on earlier steps" in inbox.render(items(studio))


def test_unknown_outcome_needs_a_decision_and_retry_needs_the_word(studio):
    studio.harness.behaviour["image:hook"] = "unknown"
    pid = studio.create()
    studio.drive(pid)
    lost = only(studio, "recovery")
    assert "charged" in text(lost) and [k for k, _ in lost.actions] == ["f", "a", "r", "d"]
    talk(studio, "1", "r", "no", "q")
    assert studio.states(pid)["image:hook"] == "outcome_unknown"
    talk(studio, "1", "r", "retry", "q")
    assert studio.states(pid)["image:hook"] == "needs_approval"  # a fresh approval, never an automatic run


def test_failed_step_shows_reason_and_can_be_rebuilt(studio):
    studio.harness.behaviour["narration"] = "terminal"
    pid = studio.create()
    studio.drive(pid)
    bad = only(studio, "failed")
    assert "simulated" in text(bad) and [k for k, _ in bad.actions] == ["b"]
    talk(studio, "1", "b", "q")
    assert studio.states(pid)["narration"] == "ready"


def test_standalone_jobs_appear_and_file_text_cannot_drive_the_terminal(tmp_path):
    env = Env(tmp_path)
    job = env.submit("fake.paid")
    (item,) = inbox.collect(env.conn, env.registry)
    assert item.kind == "approval" and "out.png" in item.title and job["id"] not in item.title
    assert inbox.clean("a\x1b[2Jb\rc") == "a[2Jbc"


def test_empty_inbox(tmp_path):
    env = Env(tmp_path)
    assert "Nothing is waiting" in inbox.render(inbox.collect(env.conn, env.registry))


def test_c_works_on_an_item_and_says_when_nothing_can_run(studio):
    studio.create()
    talk(studio, "1", "c", "q")                                  # c from the item screen
    assert only(studio, "manual")
    out = talk(studio, "c", "q")
    assert "Nothing to run" in out


def test_rejecting_needs_the_word(studio):
    pid = studio.create()
    talk(studio, "c", "q")
    need = only(studio, "manual")
    assert "ask your assistant" in text(need)
    studio.supply(need.job_id, SCRIPT)
    talk(studio, "c", "q")
    talk(studio, "1", "x", "k", "q")                             # a slip of the finger
    assert studio.states(pid)["script"] == "needs_review"
    talk(studio, "1", "x", "reject", "too long", "q")
    assert studio.states(pid)["script"] == "rejected"


def test_a_downloaded_result_can_be_attached(studio, tmp_path):
    studio.harness.behaviour["image:hook"] = "unknown"
    pid = studio.create()
    studio.drive(pid)
    lost = only(studio, "recovery")
    assert "a" in dict(lost.actions)
    talk(studio, "1", "a", str(tmp_path / "nowhere.png"), "q")
    assert studio.states(pid)["image:hook"] == "outcome_unknown"
    found = tmp_path / "my download.png"
    found.write_bytes(studio.harness.media[".png"])
    talk(studio, "1", "a", f"'{found}' ", "q")                   # dragged into the terminal
    assert studio.states(pid)["image:hook"] in ("finishing", "needs_review")


def test_abandoned_single_jobs_leave_the_list(tmp_path):
    env = Env(tmp_path)
    job = env.submit("fake.paid")
    env.conn.execute("UPDATE jobs SET state='outcome_unknown' WHERE id=?", (job["id"],))
    recovery.abandon(env.conn, job["id"], by="tty:test")
    assert inbox.collect(env.conn, env.registry) == []
