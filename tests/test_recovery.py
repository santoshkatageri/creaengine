import os
import time

import pytest

from creaengine import jobs, recovery
from creaengine.adapters.fake import FakeAdapter
from creaengine.errors import AbError

PAID = "assets/images/t/p.png"


def unknown_job(env, mode, **kw):
    j = env.submit("fake.paid", out=PAID, fake={"mode": mode}, **kw)
    env.approve(j["id"])
    w = env.worker()
    for _ in range(3):
        w.tick()
    assert env.state(j["id"]) == "outcome_unknown"
    return j["id"], w


def adapters(env):
    return {"fake": FakeAdapter(env.store)}


def reconcile(env, jid):
    return recovery.reconcile(env.conn, jid, adapters=adapters(env), ws=env.ws, clock=env.clock)


def test_single_candidate_found_by_thread_ref_is_adopted_without_new_spend(env):
    jid, w = unknown_job(env, "store_only")
    att = env.job(jid)["attempts"][0]
    assert att["state"] == "unknown" and att["thread_ref"]
    store_file = env.store / att["thread_ref"] / "p.png"
    before = store_file.read_bytes()
    assert reconcile(env, jid)["status"] == "staged"
    assert env.state(jid) == "validating"
    assert env.tick_until(w, jid, {"awaiting_review"}) == "awaiting_review"
    got = env.job(jid)
    assert len(got["attempts"]) == 1                        # recovery never starts another invocation
    assert got["attempts"][0]["state"] == "finished"
    assert store_file.read_bytes() == before                # harness store copied, never moved


def test_multiple_candidates_are_unresolved_even_if_one_is_newer(env):
    jid, _ = unknown_job(env, "two_in_store")
    att = env.job(jid)["attempts"][0]
    d = env.store / att["thread_ref"]
    os.utime(d / "p.png", (1, 1))                           # make one clearly older, one newest
    os.utime(d / "other-p.png", (time.time() + 5, time.time() + 5))
    res = reconcile(env, jid)
    assert res["status"] == "unresolved" and res["reason"] == "multiple_candidates"
    got = env.job(jid)
    assert got["state"] == "outcome_unknown" and got["artifacts"] == []     # nothing picked
    assert len(res["candidates"]) == 2


def test_no_candidates_is_an_explicit_unresolved_result(env):
    jid, _ = unknown_job(env, "unknown")                    # ambiguous exit, no thread ref, no files
    res = reconcile(env, jid)
    assert res == {"status": "unresolved", "reason": "no_candidates", "thread_ref": None}
    assert env.state(jid) == "outcome_unknown"
    reconcile(env, jid)                                     # repeated reconcile does not spam events
    assert env.events(jid).count("recovery_unresolved") == 1


def test_same_bytes_in_store_and_staging_count_as_one_candidate(env):
    """A harness that wrote to its store and the model also copied into staging is one artifact."""
    jid, _ = unknown_job(env, "store_only")
    att = env.job(jid)["attempts"][0]
    with open(os.path.join(att["staging_dir"], "copy.png"), "wb") as f:
        f.write((env.store / att["thread_ref"] / "p.png").read_bytes())
    assert reconcile(env, jid)["status"] == "staged"


def test_owner_adopt_retry_abandon(env):
    jid, w = unknown_job(env, "unknown")
    img = env.tmp / "owner-supplied.png"; img.write_bytes(env.png())
    assert recovery.adopt(env.conn, jid, img, ws=env.ws, by="owner", clock=env.clock)["status"] == "staged"
    assert img.exists()                                     # owner's file is copied, not consumed


def test_owner_retry_needs_fresh_approval_and_a_new_attempt(env):
    jid, w = unknown_job(env, "unknown")
    recovery.retry(env.conn, jid, by="owner", clock=env.clock)
    got = env.job(jid)
    assert got["state"] == "awaiting_approval" and got["attempts"][0]["state"] == "retry_authorized"
    assert "owner_retry" in env.events(jid)
    w.tick()
    assert env.job(jid)["attempt"] == 1                     # not dispatched without approval
    env.approve(jid)
    w.tick()
    assert env.job(jid)["attempt"] == 2


def test_owner_abandon_fails_job_and_keeps_the_ledger_row(env):
    jid, _ = unknown_job(env, "unknown")
    recovery.abandon(env.conn, jid, by="owner", clock=env.clock)
    got = env.job(jid)
    assert got["state"] == "failed" and got["error"]["code"] == "E_ABANDONED"
    assert got["attempts"][0]["state"] == "unknown"


def test_unsettled_spend_blocks_a_second_job_for_the_same_work_until_resolved(env):
    jid, w = unknown_job(env, "unknown")
    twin = env.submit("fake.paid", out=PAID, fake={"mode": "unknown"}, allow_versioned=True)  # new job, same spend_key
    assert twin["id"] != jid
    env.approve(twin["id"])
    w.tick()
    assert env.job(twin["id"])["attempts"] == [] and env.state(twin["id"]) == "queued"     # blocked
    recovery.abandon(env.conn, jid, by="owner", clock=env.clock)
    w.tick()
    assert env.job(twin["id"])["attempt"] == 1                                              # unblocked


def test_reconcile_refuses_jobs_that_are_not_ambiguous(env):
    j = env.submit()
    with pytest.raises(AbError):
        reconcile(env, j["id"])
