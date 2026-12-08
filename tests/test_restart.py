"""Real processes: kill -9 the worker mid-job, kill the MCP server, restart both."""
import asyncio
import json
import os
import signal
import subprocess
import sys
import time

from fastmcp import Client
from fastmcp.client.transports import StdioTransport

from creaengine import jobs
from creaengine.registry import Registry
from helpers import Env, OUT

CAPS = '''
[[capability]]
id="fake.free"
adapter="fake"
timeout_s=120
concurrency=10
[[capability]]
id="fake.paid"
adapter="fake"
cost="subscription"
approval="required"
timeout_s=120
concurrency=10
[[capability]]
id="image.generate"
adapter="manual"
timeout_s=3600
'''


def mkenv(tmp_path):
    env = Env(tmp_path)
    (env.state_dir / "capabilities.toml").write_text(CAPS)
    # same registry as the worker subprocess: approvals bind to capability execution settings,
    # so a differing registry would (correctly) invalidate them
    env.registry = Registry.load(env.state_dir / "capabilities.toml")
    return env


def penv(env):
    return {**os.environ, "AB_STATE_DIR": str(env.state_dir), "AB_ALLOW_FAKE": "1"}


def spawn_worker(env, once=False):
    cmd = [sys.executable, "-m", "creaengine", "--state-dir", str(env.state_dir), "worker", "--poll-s", "0.1"]
    if once:
        cmd.append("--once")
    return subprocess.Popen(cmd, env=penv(env), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def wait_for(env, jid, pred, timeout=20):
    end = time.time() + timeout
    while time.time() < end:
        st = env.state(jid)
        if pred(st):
            return st
        time.sleep(0.1)
    raise AssertionError(f"timeout; state={env.state(jid)}")


def stop(p):
    if p.poll() is None:
        p.send_signal(signal.SIGKILL)
    p.wait(10)
    for f in (p.stdout, p.stderr):
        f and f.close()


def test_worker_sigkilled_mid_job_free_job_recovers_on_restart(tmp_path):
    env = mkenv(tmp_path)
    j = env.submit(fake={"mode": "sleep", "seconds": 60, "only_attempt": 1})
    w1 = spawn_worker(env)
    try:
        wait_for(env, j["id"], lambda s: s == "running")
        w1.send_signal(signal.SIGKILL); w1.wait(10)
    finally:
        stop(w1)
    assert env.state(j["id"]) == "running"                        # nobody is running it
    env.conn.execute("UPDATE attempts SET lease_expires=0 WHERE job_id=?", (j["id"],))   # lease lapses
    w2 = spawn_worker(env)
    try:
        wait_for(env, j["id"], lambda s: s == "awaiting_review")
    finally:
        stop(w2)
    got = env.job(j["id"])
    assert [a["state"] for a in got["attempts"]] == ["failed", "finished"]
    assert not (env.ws_path / OUT).exists()                       # still staged until accepted


def test_worker_sigkilled_mid_paid_job_is_ambiguous_and_never_redispatched(tmp_path):
    env = mkenv(tmp_path)
    j = env.submit("fake.paid", fake={"mode": "sleep", "seconds": 60, "only_attempt": 1})
    env.approve(j["id"])
    w1 = spawn_worker(env)
    try:
        wait_for(env, j["id"], lambda s: s == "running")
        w1.send_signal(signal.SIGKILL); w1.wait(10)
    finally:
        stop(w1)
    env.conn.execute("UPDATE attempts SET lease_expires=0 WHERE job_id=?", (j["id"],))
    w2 = spawn_worker(env)
    try:
        wait_for(env, j["id"], lambda s: s == "outcome_unknown")
        time.sleep(1.0)                                            # give a bad worker time to re-dispatch
    finally:
        stop(w2)
    got = env.job(j["id"])
    assert got["state"] == "outcome_unknown" and [a["state"] for a in got["attempts"]] == ["unknown"]


def test_needs_manual_job_survives_worker_restart_and_completes(tmp_path):
    env = mkenv(tmp_path)
    j = env.submit("image.generate")
    w = spawn_worker(env, once=True); w.communicate(timeout=30)
    assert env.state(j["id"]) == "needs_manual"
    d = env.ws_path / ".agentbridge" / "inbox" / j["id"]; d.mkdir(parents=True, exist_ok=True)
    (d / "out.png").write_bytes(env.png())
    old = time.time() - 60
    os.utime(d / "out.png", (old, old))
    w = spawn_worker(env)                                          # a different worker process
    try:
        wait_for(env, j["id"], lambda s: s == "awaiting_review")
    finally:
        stop(w)


def test_stdio_mcp_server_killed_and_restarted_keeps_jobs(tmp_path):
    env = mkenv(tmp_path)
    (env.ws_path / "image-requests" / "a.md").write_text(
        "---\nid: A\nstatus: ready\ntype: image\noutput: assets/images/t/out.png\ntarget_size: 64x64\n---\n")
    tr = lambda: StdioTransport(command=sys.executable,
                                args=["-m", "creaengine", "--state-dir", str(env.state_dir), "serve",
                                      "--workspace", str(env.ws_path)], env=penv(env))

    async def first():
        async with Client(tr()) as c:
            r = await c.call_tool("submit_brief", {"path": "image-requests/a.md"})
            return (r.data or json.loads(r.content[0].text))["job"]["id"]
    jid = asyncio.run(first())                                     # client closes -> server process exits

    spawn_worker(env, once=True).communicate(timeout=30)           # no MCP server alive at all
    assert env.state(jid) == "needs_manual"

    async def second():
        async with Client(tr()) as c:
            r = await c.call_tool("get_job", {"id": jid})
            return (r.data or json.loads(r.content[0].text))["state"]
    assert asyncio.run(second()) == "needs_manual"
