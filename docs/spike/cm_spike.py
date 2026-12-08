import asyncio, json
from fastmcp import FastMCP, Client
from fastmcp.experimental.transforms.code_mode import CodeMode
mcp = FastMCP("agentbridge-spike")
@mcp.tool
def submit_job(kind: str, brief_path: str) -> dict:
    """Submit a job to the queue."""
    return {"job_id": "j-1", "kind": kind, "state": "queued"}
@mcp.tool
def get_job(job_id: str) -> dict:
    """Get job state."""
    return {"job_id": job_id, "state": "succeeded"}
mcp.add_transform(CodeMode())
async def main():
    async with Client(mcp) as c:
        tools = await c.list_tools()
        print("tools exposed:", [t.name for t in tools])
        r = await c.call_tool("search", {"query":"job"})
        print("search ->", str(r.content[0].text)[:300])
        r = await c.call_tool("execute", {"code":"j = await call_tool('submit_job', {'kind':'image','brief_path':'a.md'})\ns = await call_tool('get_job', {'job_id': j['job_id']})\nreturn s"})
        print("execute ->", str(r.content[0].text)[:300])
        r = await c.call_tool("execute", {"code":"import os\nreturn os.listdir('/')"}, raise_on_error=False)
        print("execute(import os) ->", str(r.content[0].text)[:200], r.is_error)
asyncio.run(main())
