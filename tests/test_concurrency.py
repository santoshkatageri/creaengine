"""Real OS processes against one SQLite file: claims must never double-dispatch."""
import multiprocessing as mp

import mp_helpers
from creaengine import jobs
from creaengine.registry import Capability, Registry
from helpers import Env


def pool(n):
    return mp.get_context("spawn").Pool(n)


def test_concurrent_claims_never_dispatch_the_same_attempt_twice(tmp_path):
    env = Env(tmp_path, capabilities=list(mp_helpers.REG.all()))
    ids = {env.submit(out=f"assets/images/t/{i}.png")["id"] for i in range(40)}
    with pool(6) as p:
        results = p.starmap(mp_helpers.claim_all, [(str(env.db), f"w{i}") for i in range(6)])
    claims = [c for r in results for c in r]
    assert len(claims) == 40
    assert {c[0] for c in claims} == ids                       # every job claimed...
    assert len({c[0] for c in claims}) == 40                   # ...exactly once
    rows = env.conn.execute("SELECT job_id, COUNT(*) n FROM attempts GROUP BY job_id").fetchall()
    assert len(rows) == 40 and all(r["n"] == 1 for r in rows)
    assert all(env.state(i) == "leased" for i in ids)


def test_concurrent_claims_consume_each_approval_once(tmp_path):
    env = Env(tmp_path, capabilities=list(mp_helpers.REG.all()))
    ids = []
    for i in range(20):
        j = env.submit("fake.paid", out=f"assets/images/t/p{i}.png")
        env.approve(j["id"]); ids.append(j["id"])
    with pool(5) as p:
        results = p.starmap(mp_helpers.claim_all, [(str(env.db), f"w{i}") for i in range(5)])
    claims = [c for r in results for c in r]
    assert len(claims) == 20 and len({c[0] for c in claims}) == 20
    assert len({c[2] for c in claims}) == 20                    # 20 distinct approvals, none reused
    assert env.conn.execute("SELECT COUNT(*) FROM approvals WHERE used_attempt_id IS NOT NULL").fetchone()[0] == 20


def test_concurrent_duplicate_submissions_collapse_to_one_job(tmp_path):
    env = Env(tmp_path, capabilities=list(mp_helpers.REG.all()))
    with pool(8) as p:
        out = p.starmap(mp_helpers.submit_same, [(str(env.db), str(env.ws_path), i) for i in range(16)])
    assert len({o[0] for o in out}) == 1
    assert sum(1 for o in out if not o[1]) == 1               # exactly one creator, 15 deduplicated
    assert env.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1
