import errno
import os

import pytest

from creaengine import jobs, promote
from helpers import OUT, SimulatedCrash

POINTS = ["before_link", "after_link", "after_fsync", "after_record", "after_unlink_staged"]


def ready(env, fake=None, **kw):
    j = env.submit(fake=fake or {"color": (1, 2, 3)}, **kw)
    env.to_promoting(j["id"])
    return j["id"]


def final(env, rel=OUT):
    return env.ws_path / rel


def staged_bytes(env, jid):
    return open(env.job(jid)["artifacts"][0]["staged_path"], "rb").read()


def crash_at(point):
    def hook(p):
        if p == point:
            raise SimulatedCrash(p)
    return hook


def test_promotes_exclusively_after_accept_and_removes_staged_copy(env):
    j = env.submit(fake={"color": (1, 2, 3)})
    env.to_review(j["id"])
    assert not final(env).exists()                       # nothing at the final path before accept
    jobs.review(env.conn, j["id"], "accept", clock=env.clock)
    want = staged_bytes(env, j["id"]); staged = env.job(j["id"])["artifacts"][0]["staged_path"]
    r = promote.promote_job(env.conn, j["id"], ws=env.ws, clock=env.clock)
    assert r["status"] == "succeeded" and final(env).read_bytes() == want
    assert not os.path.exists(staged)
    assert env.job(j["id"])["artifacts"][0]["state"] == "promoted"


def test_existing_file_is_never_overwritten_and_job_blocks(env):
    jid = ready(env)
    final(env).parent.mkdir(parents=True, exist_ok=True)
    final(env).write_bytes(b"PRECIOUS")                  # appears after submit, before promotion
    r = promote.promote_job(env.conn, jid, ws=env.ws, clock=env.clock)
    assert r["status"] == "blocked" and r["error"]["code"] == "E_OUTPUT_EXISTS"
    assert final(env).read_bytes() == b"PRECIOUS"
    assert env.state(jid) == "promoting" and os.path.exists(env.job(jid)["artifacts"][0]["staged_path"])
    # worker ticks leave a blocked job alone
    env.worker().tick()
    assert final(env).read_bytes() == b"PRECIOUS"


def test_owner_can_unblock_with_versioned_name_original_untouched(env):
    jid = ready(env)
    final(env).parent.mkdir(parents=True, exist_ok=True); final(env).write_bytes(b"PRECIOUS")
    promote.promote_job(env.conn, jid, ws=env.ws, clock=env.clock)
    promote.allow_versioned(env.conn, jid, by="owner", clock=env.clock)
    r = promote.promote_job(env.conn, jid, ws=env.ws, clock=env.clock)
    assert r["status"] == "succeeded" and r["promoted"][0]["final"] == "assets/images/t/out-v2.png"
    assert final(env).read_bytes() == b"PRECIOUS"
    assert final(env, "assets/images/t/out-v2.png").exists()


def test_identical_content_already_present_is_adopted_not_duplicated(env):
    jid = ready(env)
    final(env).parent.mkdir(parents=True, exist_ok=True)
    final(env).write_bytes(staged_bytes(env, jid))       # e.g. crash survivor
    r = promote.promote_job(env.conn, jid, ws=env.ws, clock=env.clock)
    assert r["status"] == "succeeded"
    assert sorted(os.listdir(final(env).parent)) == ["out.png"]


@pytest.mark.parametrize("point", POINTS)
def test_crash_at_every_promotion_step_reconciles_without_loss_or_overwrite(env, point):
    other = final(env, "assets/images/t/keep.png")
    other.parent.mkdir(parents=True, exist_ok=True); other.write_bytes(b"UNRELATED")
    jid = ready(env)
    want = staged_bytes(env, jid)
    with pytest.raises(SimulatedCrash):
        promote.promote_job(env.conn, jid, ws=env.ws, clock=env.clock, hook=crash_at(point))
    # the "restarted worker": plain tick runs the reconciler
    env.worker().tick()
    assert env.state(jid) == "succeeded"
    assert final(env).read_bytes() == want               # content intact, exactly once
    assert other.read_bytes() == b"UNRELATED"
    assert sorted(os.listdir(final(env).parent)) == ["keep.png", "out.png"]   # no tmp/dup files
    art = env.job(jid)["artifacts"][0]
    assert art["state"] == "promoted" and not os.path.exists(art["staged_path"])


@pytest.mark.parametrize("point", ["after_link", "after_fsync"])
def test_crash_then_foreign_file_cannot_be_overwritten_by_reconcile(env, point):
    jid = ready(env)
    with pytest.raises(SimulatedCrash):
        promote.promote_job(env.conn, jid, ws=env.ws, clock=env.clock, hook=crash_at(point))
    final(env).unlink(); final(env).write_bytes(b"FOREIGN")      # someone replaced it meanwhile
    r = promote.promote_job(env.conn, jid, ws=env.ws, clock=env.clock)
    assert r["status"] == "blocked" and final(env).read_bytes() == b"FOREIGN"
    assert os.path.exists(env.job(jid)["artifacts"][0]["staged_path"])     # nothing lost


def test_cross_device_fallback_copies_to_temp_then_links_exclusively(env, monkeypatch):
    jid = ready(env)
    want = staged_bytes(env, jid)
    calls = {"n": 0}
    real = os.link

    def fake_link(src, dst, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError(errno.EXDEV, "cross-device")
        return real(src, dst, **kw)
    monkeypatch.setattr(promote, "_link", fake_link)
    assert promote.promote_job(env.conn, jid, ws=env.ws, clock=env.clock)["status"] == "succeeded"
    assert final(env).read_bytes() == want
    assert sorted(os.listdir(final(env).parent)) == ["out.png"]            # temp removed


def test_cross_device_fallback_still_refuses_to_overwrite(env, monkeypatch):
    jid = ready(env)
    final(env).parent.mkdir(parents=True, exist_ok=True); final(env).write_bytes(b"PRECIOUS")
    monkeypatch.setattr(promote, "_link", lambda *a, **k: (_ for _ in ()).throw(OSError(errno.EXDEV, "x")))
    r = promote.promote_job(env.conn, jid, ws=env.ws, clock=env.clock)
    assert r["status"] == "blocked" and final(env).read_bytes() == b"PRECIOUS"
    assert sorted(os.listdir(final(env).parent)) == ["out.png"]


def test_directory_swapped_to_symlink_before_promotion_writes_nothing_outside(env, tmp_path):
    jid = ready(env)
    outside = tmp_path / "outside"; outside.mkdir()
    (env.ws_path / "assets" / "images").mkdir(parents=True, exist_ok=True)
    os.symlink(outside, env.ws_path / "assets" / "images" / "t")
    r = promote.promote_job(env.conn, jid, ws=env.ws, clock=env.clock)
    assert r["status"] == "blocked" and r["error"]["code"] == "E_PATH_ESCAPE"
    assert os.listdir(outside) == []


def test_staged_file_tampered_after_validation_is_refused(env):
    jid = ready(env)
    with open(env.job(jid)["artifacts"][0]["staged_path"], "ab") as f:
        f.write(b"tamper")
    r = promote.promote_job(env.conn, jid, ws=env.ws, clock=env.clock)
    assert r["status"] == "blocked" and r["error"]["code"] == "E_PROMOTE_HASH_MISMATCH"
    assert not final(env).exists()


def test_lost_staged_and_final_is_reported_not_guessed(env):
    jid = ready(env)
    os.unlink(env.job(jid)["artifacts"][0]["staged_path"])
    r = promote.promote_job(env.conn, jid, ws=env.ws, clock=env.clock)
    assert r["status"] == "blocked" and r["error"]["code"] == "E_PROMOTE_LOST"


def test_blocked_promotion_can_be_cancelled_and_keeps_staged_file(env):
    jid = ready(env)
    final(env).parent.mkdir(parents=True, exist_ok=True); final(env).write_bytes(b"PRECIOUS")
    promote.promote_job(env.conn, jid, ws=env.ws, clock=env.clock)
    jobs.cancel(env.conn, jid, clock=env.clock)
    assert env.state(jid) == "cancelled" and os.path.exists(env.job(jid)["artifacts"][0]["staged_path"])
    assert final(env).read_bytes() == b"PRECIOUS"
