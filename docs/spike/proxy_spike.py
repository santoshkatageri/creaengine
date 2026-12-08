import asyncio
from fastmcp import FastMCP, Client
from fastmcp.server import create_proxy
child = FastMCP("child")
@child.tool
def ping(x: str) -> str:
    "echo"
    return x
parent = FastMCP("parent")
parent.mount(child, namespace="eleven")
async def main():
    async with Client(parent) as c:
        print("mounted:", [t.name for t in await c.list_tools()])
    px = create_proxy(child, name="px")
    async with Client(px) as c:
        print("proxy:", [t.name for t in await c.list_tools()], (await c.call_tool("ping",{"x":"hi"})).data)
asyncio.run(main())
