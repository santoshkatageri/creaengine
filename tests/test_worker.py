import os
import threading
import time

import pytest

from creaengine import jobs
from helpers import Env, OUT, SimulatedCrash, caps


def final(env, rel=OUT):
    return env.ws_path / rel


# ------------------------------------------------------------------ happy path / review

def test_free_job_end_to_end_stages_then_promotes_only_after_accept(env):
    j = env.submit(fake={"color": (9, 9, 9)})
    w = env.to_review(j["id"])
    got = env.job(j["id"])
    art = got["artifacts"][0]
    assert os.path.exists(art["staged_path"]) and ".agentbridge/staging" in art["staged_path"]
    assert (art["width"], art["height"]) == (64, 64) and art["has_alpha"] == 0
    assert not final(env).exists()
    jobs.review(env.conn, j["id"], "accept", "looks right", clock=env.clock)
    assert env.tick_until(w, j["id"], {"succeeded"}) == "succeeded"
    assert final(env).exists() and not os.path.exists(art["staged_path"])


def test_review_rejection_leaves_staged_artifacts_available_and_final_absent(env):
    j = env.submit()
    env.to_review(j["id"])
    staged = env.job(j["id"])["artifacts"][0]["staged_path"]
    jobs.review(env.conn, j["id"], "reject", "wrong palette", clock=env.clock)
    got = env.job(j["id"])
    assert got["state"] == "failed" and got["error"]["code"] == "E_REVIEW_REJECTED"
    assert got["review"]["decision"] == "reject" and got["review"]["note"] == "wrong palette"
    assert os.path.exists(staged) and got["artifacts"][0]["state"] == "staged"
    assert not final(env).exists()


def test_rejection_with_requeue_keeps_old_staged_file_and_supersedes_it(env):
    j = env.submit(fake={"color": (1, 1, 1)})
    w = env.to_review(j["id"])
    first = env.job(j["id"])["artifacts"][0]["staged_path"]
    jobs.review(env.conn, j["id"], "reject", "again", requeue=True, clock=env.clock)
    assert env.state(j["id"]) == "queued"
    env.to_review(j["id"], w)
    arts = env.job(j["id"])["artifacts"]
    assert sorted(a["state"] for a in arts) == ["staged", "superseded"]
    assert os.path.exists(first)                                   # still inspectable
    jobs.review(env.conn, j["id"], "accept", clock=env.clock)
    env.tick_until(w, j["id"], {"succeeded"})
    assert env.state(j["id"]) == "succeeded"
    assert sorted(os.listdir(final(env).parent)) == ["out.png"]    # only the accepted one


def test_validation_failure_keeps_staged_file_and_records_measured_facts(env):
    j = env.submit(fake={"size": (1254, 1254)}, spec={"target_size": "1280x720"})
    w = env.worker()
    assert env.tick_until(w, j["id"], {"failed"}) == "failed"
    got = env.job(j["id"])
    assert got["error"]["code"] == "E_VALIDATION_FAILED"
    assert got["error"]["data"]["failures"][0]["actual"] == "1254x1254"
    assert os.path.exists(got["artifacts"][0]["staged_path"]) and not final(env).exists()


# ------------------------------------------------------------------ timeout / cancel / failure

def test_free_timeout_retries_once_then_fails_with_retries_exhausted(tmp_path):
    env = Env(tmp_path, capabilities=caps(free_timeout=0.3))
    j = env.submit(fake={"mode": "sleep", "seconds": 30})
    w = env.worker()
    assert env.tick_until(w, j["id"], {"failed"}, n=6) == "failed"
    got = env.job(j["id"])
    assert [a["state"] for a in got["attempts"]] == ["failed", "failed"] and got["attempt"] == 2
    assert got["error"]["code"] == "E_ADAPTER_TIMEOUT" and got["error"]["retryable"]
    assert "retry_scheduled" in env.events(j["id"]) and "retries_exhausted" in env.events(j["id"])


def test_spend_bearing_timeout_is_ambiguous_never_auto_retried(tmp_path):
    env = Env(tmp_path, capabilities=caps(paid_timeout=0.3))
    j = env.submit("fake.paid", out="assets/images/t/p.png", fake={"mode": "sleep", "seconds": 30})
    env.approve(j["id"])
    w = env.worker()
    for _ in range(5):
        w.tick()
    got = env.job(j["id"])
    assert got["state"] == "outcome_unknown"
    assert [a["state"] for a in got["attempts"]] == ["unknown"]     # one invocation, no retry
    env.offset += 10_000                                           # even much later: no auto requeue
    w.tick()
    assert env.state(j["id"]) == "outcome_unknown" and len(env.job(j["id"])["attempts"]) == 1


def run_in_thread(env):
    """Worker is built inside the thread: sqlite connections are thread-bound."""
    t = threading.Thread(target=lambda: env.worker().tick(), daemon=True)
    t.start()
    return t


def wait_state(env, jid, state, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        if env.state(jid) == state:
            return True
        time.sleep(0.02)
    return False


def test_cancel_running_free_job_is_cooperative_and_retains_staging(env):
    j = env.submit(fake={"mode": "sleep", "seconds": 30})
    t = run_in_thread(env)
    assert wait_state(env, j["id"], "running")
    jobs.cancel(env.conn, j["id"], clock=env.clock)
    t.join(5)
    got = env.job(j["id"])
    assert got["state"] == "cancelled" and got["attempts"][0]["state"] == "cancelled"
    assert os.path.isdir(got["attempts"][0]["staging_dir"]) and not final(env).exists()


def test_cancel_running_spend_bearing_job_is_not_assumed_clean(env):
    j = env.submit("fake.paid", out="assets/images/t/p.png", fake={"mode": "sleep", "seconds": 30})
    env.approve(j["id"])
    t = run_in_thread(env)
    assert wait_state(env, j["id"], "running")
    jobs.cancel(env.conn, j["id"], clock=env.clock)
    t.join(5)
    assert env.state(j["id"]) == "outcome_unknown"
    assert env.job(j["id"])["attempts"][0]["state"] == "unknown"


def test_adapter_exception_retries_free_but_is_ambiguous_for_spend(env):
    f = env.submit(fake={"mode": "raise"})
    p = env.submit("fake.paid", out="assets/images/t/p.png", fake={"mode": "raise"})
    env.approve(p["id"])
    w = env.worker()
    for _ in range(6):
        w.tick()
    assert env.state(f["id"]) == "failed" and env.job(f["id"])["attempt"] == 2
    assert env.state(p["id"]) == "outcome_unknown" and env.job(p["id"])["attempt"] == 1


def test_retryable_failure_then_success_on_second_attempt(env):
    j = env.submit(fake={"mode": "retryable", "fail_times": 1})
    w = env.to_review(j["id"])
    assert env.job(j["id"])["attempt"] == 2


def test_extra_files_from_adapter_are_unresolved_not_silently_accepted(env):
    j = env.submit(fake={"mode": "extra_files"})
    w = env.worker()
    for _ in range(3):
        w.tick()
    got = env.job(j["id"])
    assert got["state"] == "outcome_unknown" and got["artifacts"] == []
    assert "recovery_unresolved" in env.events(j["id"])


# ------------------------------------------------------------------ crash / lease recovery

def test_worker_killed_mid_run_free_job_is_requeued_and_completes(env):
    j = env.submit()
    crashing = env.worker(lease_s=60, hook=lambda p: (_ for _ in ()).throw(SimulatedCrash()) if p == "after_start" else None)
    with pytest.raises(SimulatedCrash):
        crashing.tick()
    assert env.state(j["id"]) == "running"                          # the dead worker left it running
    env.offset += 120                                               # lease expires
    w = env.worker()
    w.tick()                                                        # reaper requeues + runs again
    assert env.to_review(j["id"], w) is w
    assert [a["state"] for a in env.job(j["id"])["attempts"]] == ["failed", "finished"]


def test_worker_killed_before_start_never_spawned_adapter(env):
    free = env.submit(out="assets/images/t/f.png")
    paid = env.submit("fake.paid", out="assets/images/t/p.png")
    env.approve(paid["id"])
    jobs.claim_next(env.conn, registry=env.registry, worker_id="dead", lease_s=30, clock=env.clock)
    jobs.claim_next(env.conn, registry=env.registry, worker_id="dead", lease_s=30, clock=env.clock)
    env.offset += 60
    reaped = jobs.reap_expired(env.conn, registry=env.registry, clock=env.clock)
    assert {r["was"] for r in reaped} == {"reserved"}
    assert env.state(free["id"]) == "queued"
    assert env.state(paid["id"]) == "awaiting_approval"            # approval was consumed: needs a new one
    assert [a["state"] for a in env.job(paid["id"])["attempts"]] == ["not_started"]


def test_spend_bearing_worker_crash_after_start_is_never_requeued(env):
    j = env.submit("fake.paid", out="assets/images/t/p.png")
    env.approve(j["id"])
    crashing = env.worker(hook=lambda p: (_ for _ in ()).throw(SimulatedCrash()) if p == "after_start" else None)
    with pytest.raises(SimulatedCrash):
        crashing.tick()
    env.offset += 10_000
    w = env.worker()
    for _ in range(4):
        w.tick()
    got = env.job(j["id"])
    assert got["state"] == "outcome_unknown" and [a["state"] for a in got["attempts"]] == ["unknown"]
    assert env.conn.execute("SELECT COUNT(*) FROM attempts WHERE job_id=?", (j["id"],)).fetchone()[0] == 1


def test_expired_approval_between_claim_loop_passes_blocks_dispatch(env):
    j = env.submit("fake.paid", out="assets/images/t/p.png")
    env.approve(j["id"], ttl_s=30)
    env.offset += 31
    env.worker().tick()
    assert env.state(j["id"]) == "awaiting_approval" and env.job(j["id"])["attempts"] == []


# ------------------------------------------------------------------ manual adapter

def drop(env, jid, name="out.png", data=None):
    d = env.ws_path / ".agentbridge" / "inbox" / jid
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_bytes(data if data is not None else env.png())
    return d / name


def test_manual_adapter_end_to_end(env):
    j = env.submit("image.generate")
    w = env.worker()
    w.tick()
    assert env.state(j["id"]) == "needs_manual"
    packet = (env.ws_path / ".agentbridge" / "outbox" / f"{j['id']}.md").read_text()
    assert "out.png" in packet and f"inbox/{j['id']}" in packet and "<brief>" in packet
    assert (env.ws_path / ".agentbridge" / ".gitignore").read_text().strip() == "*"
    w.tick()
    assert env.state(j["id"]) == "needs_manual"                    # nothing dropped yet
    drop(env, j["id"])
    assert env.tick_until(w, j["id"], {"awaiting_review"}) == "awaiting_review"
    assert not final(env).exists()
    jobs.review(env.conn, j["id"], "accept", clock=env.clock)
    assert env.tick_until(w, j["id"], {"succeeded"}) == "succeeded" and final(env).exists()


def test_manual_extra_file_is_unresolved_and_newest_is_never_picked(env):
    j = env.submit("image.generate")
    w = env.worker(); w.tick()
    right = drop(env, j["id"])
    time.sleep(0.01)
    drop(env, j["id"], name="out-final-FINAL.png", data=env.png(color=(255, 0, 0)))   # newer decoy
    for _ in range(3):
        w.tick()
    assert env.state(j["id"]) == "needs_manual" and env.job(j["id"])["artifacts"] == []
    ev = [e for e in env.job(j["id"], events=50)["events"] if e["kind"] == "unresolved_candidates"]
    assert len(ev) == 1 and "extra_files" in ev[0]["data_json"]     # reported once, not every poll
    os.unlink(env.ws_path / ".agentbridge" / "inbox" / j["id"] / "out-final-FINAL.png")
    assert env.tick_until(w, j["id"], {"awaiting_review"}) == "awaiting_review"


def test_manual_symlink_in_inbox_is_rejected(env, tmp_path):
    j = env.submit("image.generate")
    w = env.worker(); w.tick()
    (tmp_path / "secret.png").write_bytes(env.png())
    d = env.ws_path / ".agentbridge" / "inbox" / j["id"]; d.mkdir(parents=True, exist_ok=True)
    os.symlink(tmp_path / "secret.png", d / "out.png")
    for _ in range(2):
        w.tick()
    assert env.state(j["id"]) == "needs_manual" and env.job(j["id"])["artifacts"] == []
    assert "unresolved_candidates" in env.events(j["id"])


def test_manual_half_written_file_waits_until_settled(tmp_path):
    env = Env(tmp_path, settle_s=30.0)
    j = env.submit("image.generate")
    w = env.worker(); w.tick()
    drop(env, j["id"])
    w.tick()
    assert env.state(j["id"]) == "needs_manual"                    # modified "just now": still settling
    env.offset += 60
    assert env.tick_until(w, j["id"], {"awaiting_review"}) == "awaiting_review"


def test_manual_wrong_dimensions_fail_validation_and_stay_staged(env):
    j = env.submit("image.generate")
    w = env.worker(); w.tick()
    drop(env, j["id"], data=env.png(100, 100))
    assert env.tick_until(w, j["id"], {"failed"}) == "failed"
    got = env.job(j["id"])
    assert got["error"]["code"] == "E_VALIDATION_FAILED" and os.path.exists(got["artifacts"][0]["staged_path"])
    assert not final(env).exists()


def test_existing_outputs_survive_full_workflow_with_versioning(env):
    target = final(env); target.parent.mkdir(parents=True); target.write_bytes(b"PRECIOUS")
    j = env.submit("image.generate", allow_versioned=True)
    w = env.worker(); w.tick(); drop(env, j["id"])
    env.tick_until(w, j["id"], {"awaiting_review"})
    jobs.review(env.conn, j["id"], "accept", clock=env.clock)
    assert env.tick_until(w, j["id"], {"succeeded"}) == "succeeded"
    assert target.read_bytes() == b"PRECIOUS"
    assert (target.parent / "out-v2.png").read_bytes() == env.png()
