import asyncio, time, pydantic_monty as m
async def run(label, code, limits=None, ext=None):
    t=time.time()
    try:
        async with m.AsyncMonty() as pool, pool.checkout(limits=limits) as s:
            r=await s.feed_run(code, external_lookup=ext)
        print(f"[OK ] {label}: {r!r} ({(time.time()-t)*1000:.0f}ms)")
    except BaseException as e:
        print(f"[ERR] {label}: {type(e).__name__}: {str(e)[:150]}")
async def main():
    await run("arith", "sum(i*i for i in range(10))")
    await run("import os", "import os\nos.listdir('/')")
    await run("import subprocess", "import subprocess\nsubprocess.run(['ls'])")
    await run("open()", "open('/etc/passwd').read()")
    await run("pathlib read", "from pathlib import Path\nPath('/etc/passwd').read_text()")
    await run("import json,re,sys,typing,asyncio", "import json, re, sys, typing, asyncio\n'ok'")
    await run("class def", "class A:\n  def f(self): return 1\nA().f()")
    await run("infinite loop", "while True: pass", limits={"max_feed_duration_secs":0.5})
    await run("memory bomb", "x=[0]*10**9\nlen(x)", limits={"max_memory":50_000_000})
    await run("recursion", "def f(n): return f(n+1)\nf(0)", limits={"max_recursion_depth":100})
    calls=[]
    async def submit_job(kind, brief): calls.append((kind,brief)); return {"job_id":"j1","state":"queued"}
    await run("external fn", "r = await submit_job(kind='image', brief='x.md')\nr", ext={"submit_job":submit_job})
    await run("eval/exec", "eval('1+1')")
    await run("__import__", "__import__('os')")
asyncio.run(main())
