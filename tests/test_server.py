import asyncio
import json

import pytest
from fastmcp import Client

from creaengine import jobs
from creaengine.server import OWNER_ONLY, create_server
from helpers import OUT

BRIEF = """---
id: IMG-9
status: ready
type: image
output: assets/images/t/out.png
target_size: 64x64
---
body
"""


def run(coro):
    return asyncio.run(coro)


def data(res):
    if getattr(res, "data", None) is not None:
        return res.data
    return json.loads(res.content[0].text)


def server(env):
    return create_server(env.db, env.ws_path, env.registry)


def test_mcp_exposes_no_owner_only_tools(env):
    async def go():
        async with Client(server(env)) as c:
            return {t.name for t in await c.list_tools()}
    names = run(go())
    assert names >= {"submit_brief", "get_job", "review", "cancel_job", "scan_briefs", "list_capabilities"}
    assert not (names & OWNER_ONLY) and not any("approve" in n or "recover" in n for n in names)


def test_director_flow_over_mcp_and_job_survives_disconnect_and_new_server(env):
    (env.ws_path / "image-requests" / "a.md").write_text(BRIEF)

    async def submit():
        async with Client(server(env)) as c:
            r = data(await c.call_tool("submit_brief", {"path": "image-requests/a.md"}))
            return r["job"]["id"]
    jid = run(submit())                                   # client + server instance gone now
    assert env.state(jid) == "queued"                     # state is in SQLite, not in the session

    w = env.worker(); w.tick()                            # worker runs with no MCP server alive
    assert env.state(jid) == "needs_manual"

    async def again():
        async with Client(server(env)) as c:              # brand-new server instance
            return data(await c.call_tool("get_job", {"id": jid}))
    assert run(again())["state"] == "needs_manual"


def test_director_can_review_but_not_approve_and_errors_are_structured(env):
    j = env.submit()
    env.to_review(j["id"])

    async def go():
        async with Client(server(env)) as c:
            await c.call_tool("review", {"id": j["id"], "decision": "accept", "note": "ok"})
            with pytest.raises(Exception) as e:
                await c.call_tool("review", {"id": j["id"], "decision": "accept"})   # wrong state now
            with pytest.raises(Exception):
                await c.call_tool("submit_brief", {"path": "../../etc/passwd"})
            with pytest.raises(Exception):
                await c.call_tool("approve", {"id": j["id"]})                          # no such tool
            return str(e.value)
    msg = run(go())
    assert "E_" in msg
    assert env.state(j["id"]) == "promoting"


def test_paid_job_via_mcp_waits_for_owner_approval_and_cannot_be_unblocked_by_director(env):
    async def go():
        async with Client(server(env)) as c:
            r = data(await c.call_tool("submit_job", {"type": "fake.paid", "spec": {"target_size": "64x64"},
                                                      "outputs": [OUT]}))
            jid = r["job"]["id"]
            w = data(await c.call_tool("wait_job", {"id": jid, "timeout_s": 0.5}))
            return jid, w["state"]
    jid, st = run(go())
    assert st == "awaiting_approval"
    env.worker().tick()
    assert env.state(jid) == "awaiting_approval" and env.job(jid)["attempts"] == []
