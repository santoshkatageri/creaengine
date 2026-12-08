import os

import pytest

from creaengine import jobs
from creaengine.errors import AbError
from creaengine.registry import Capability, Registry
from helpers import OUT


def test_submit_is_idempotent(env):
    a = env.submit()
    again, dup = jobs.submit(env.conn, registry=env.registry, ws=env.ws, type_="fake.free",
                             spec=a["spec"], outputs=[OUT], clock=env.clock)
    assert dup is True and again["id"] == a["id"]
    assert env.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1
    other = env.submit(out="assets/images/t/other.png")
    assert other["id"] != a["id"]


def test_resubmit_after_cancel_creates_a_new_job(env):
    a = env.submit()
    jobs.cancel(env.conn, a["id"], clock=env.clock)
    b = env.submit()
    assert b["id"] != a["id"] and b["state"] == "queued"


def test_existing_output_is_never_overwritten_and_submit_refuses(env):
    target = env.ws_path / OUT
    target.parent.mkdir(parents=True); target.write_bytes(b"PRECIOUS")
    with pytest.raises(AbError) as e:
        env.submit()
    assert e.value.code == "E_OUTPUT_EXISTS"
    assert target.read_bytes() == b"PRECIOUS" and os.listdir(target.parent) == ["out.png"]
    assert env.submit(allow_versioned=True)["state"] == "queued"


@pytest.mark.parametrize("bad", ["../escape.png", "/tmp/abs.png", "assets/../x.png", "brand-kit/x.png"])
def test_workspace_escapes_rejected_at_submit(env, bad):
    with pytest.raises(AbError) as e:
        env.submit(out=bad)
    assert e.value.code == "E_PATH_ESCAPE"
    assert env.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0


def test_symlink_escape_rejected_at_submit(env, tmp_path):
    (tmp_path / "outside").mkdir()
    os.symlink(tmp_path / "outside", env.ws_path / "assets" / "esc")
    os.symlink(env.ws_path / "brand-kit", env.ws_path / "assets" / "shared")
    for p in ("assets/esc/a.png", "assets/shared/a.png"):
        with pytest.raises(AbError) as e:
            env.submit(out=p)
        assert e.value.code == "E_PATH_ESCAPE"


def test_free_job_is_queued_and_spend_bearing_job_waits_for_approval(env):
    assert env.submit()["state"] == "queued"
    assert env.submit("fake.paid", out="assets/images/t/p.png")["state"] == "awaiting_approval"


def test_spend_capability_cannot_be_configured_without_approval():
    with pytest.raises(ValueError):
        Capability("x", "fake", cost="paid", approval="auto")


def claim(env, **kw):
    return jobs.claim_next(env.conn, registry=env.registry, worker_id="w1", clock=env.clock, **kw)


def test_claim_creates_exactly_one_attempt_and_job_is_leased(env):
    j = env.submit()
    c = claim(env)
    assert c["job"]["id"] == j["id"] and c["attempt"]["n"] == 1 and env.state(j["id"]) == "leased"
    assert claim(env) is None


def test_missing_approval_sends_job_back_instead_of_dispatching(env):
    j = env.submit("fake.paid", out="assets/images/t/p.png")
    env.conn.execute("UPDATE jobs SET state='queued' WHERE id=?", (j["id"],))   # simulate a bypass attempt
    assert claim(env) is None
    assert env.state(j["id"]) == "awaiting_approval"
    assert env.conn.execute("SELECT COUNT(*) FROM attempts").fetchone()[0] == 0


def test_approval_is_single_use(env):
    j = env.submit("fake.paid", out="assets/images/t/p.png")
    env.approve(j["id"])
    c = claim(env)
    assert c and c["attempt"]["approval_id"]
    # a requeue without a new approval can never dispatch again
    env.conn.execute("UPDATE jobs SET state='queued', max_attempts=5 WHERE id=?", (j["id"],))
    assert claim(env) is None
    assert env.state(j["id"]) == "awaiting_approval"


def test_approval_expiry_is_checked_at_dispatch_time(env):
    j = env.submit("fake.paid", out="assets/images/t/p.png")
    env.approve(j["id"], ttl_s=60)
    env.offset = 61                       # time passes between approval and dispatch
    assert claim(env) is None
    assert env.state(j["id"]) == "awaiting_approval"
    assert "approval_expired" in env.events(j["id"])
    assert env.conn.execute("SELECT COUNT(*) FROM attempts").fetchone()[0] == 0


def test_changed_execution_settings_invalidate_approval(env):
    j = env.submit("fake.paid", out="assets/images/t/p.png")
    env.approve(j["id"])
    env.registry = Registry([Capability("fake.free", "fake"),
                             Capability("fake.paid", "fake", cost="subscription", approval="required",
                                        timeout_s=9999, concurrency=100)])
    assert claim(env) is None
    assert env.state(j["id"]) == "awaiting_approval" and "approval_invalidated" in env.events(j["id"])


def test_changed_input_file_cancels_job_before_dispatch(env):
    brief = env.ws_path / "image-requests" / "b.md"; brief.write_text("v1")
    ref = env.ws_path / "brand-kit" / "ref.png"; ref.write_bytes(b"ref1")
    ws = env.ws
    j, _ = jobs.submit(env.conn, registry=env.registry, ws=ws, type_="fake.free", spec={"x": 1},
                       outputs=[OUT], inputs={"image-requests/b.md": jobs.sha256_file(brief),
                                              "brand-kit/ref.png": jobs.sha256_file(ref)}, clock=env.clock)
    ref.write_bytes(b"ref2-changed")
    assert claim(env) is None
    got = env.job(j["id"])
    assert got["state"] == "cancelled" and got["error"]["code"] == "E_INPUT_CHANGED"


def test_per_capability_concurrency_limit(env):
    env.registry = Registry([Capability("fake.free", "fake", concurrency=1)])
    a = env.submit(out="assets/images/t/1.png"); b = env.submit(out="assets/images/t/2.png")
    assert claim(env)["job"]["id"] == a["id"]
    assert claim(env) is None and env.state(b["id"]) == "queued"


def test_review_and_cancel_state_rules(env):
    j = env.submit()
    with pytest.raises(AbError):
        jobs.review(env.conn, j["id"], "accept", clock=env.clock)       # not awaiting_review
    jobs.cancel(env.conn, j["id"], clock=env.clock)
    with pytest.raises(AbError):
        jobs.cancel(env.conn, j["id"], clock=env.clock)                 # already terminal
