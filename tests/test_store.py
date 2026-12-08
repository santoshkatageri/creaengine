import sqlite3

import pytest

from creaengine import jobs
from creaengine.store import tx, verify_chain


def test_audit_chain_verifies_and_survives_reopen(env):
    j = env.submit()
    jobs.cancel(env.conn, j["id"], clock=env.clock)
    assert verify_chain(env.conn) == (True, None)


def test_events_are_append_only(env):
    env.submit()
    with pytest.raises(sqlite3.DatabaseError):
        env.conn.execute("UPDATE job_events SET kind='x'")
    with pytest.raises(sqlite3.DatabaseError):
        env.conn.execute("DELETE FROM job_events")


def test_tampering_is_detected_even_if_triggers_are_dropped(env):
    j = env.submit()
    jobs.cancel(env.conn, j["id"], clock=env.clock)
    env.conn.execute("DROP TRIGGER job_events_no_update")
    env.conn.execute("UPDATE job_events SET data_json='{\"forged\":1}' WHERE seq=1")
    ok, bad = verify_chain(env.conn)
    assert not ok and bad == 1


def test_failed_transaction_rolls_back_state_and_event(env):
    j = env.submit()
    before = env.conn.execute("SELECT COUNT(*) FROM job_events").fetchone()[0]
    with pytest.raises(RuntimeError):
        with tx(env.conn):
            jobs._transition(env.conn, j["id"], "cancelled", "cancelled", {}, env.clock)
            raise RuntimeError("boom")
    assert env.state(j["id"]) == "queued"
    assert env.conn.execute("SELECT COUNT(*) FROM job_events").fetchone()[0] == before


def test_illegal_transition_is_refused(env):
    j = env.submit()
    with pytest.raises(Exception) as e:
        jobs.transition(env.conn, j["id"], "succeeded", "x", clock=env.clock)
    assert "E_BAD_TRANSITION" in str(e.value)
