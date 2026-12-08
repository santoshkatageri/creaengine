from __future__ import annotations

import time
from pathlib import Path

from creaengine import jobs
from creaengine.adapters.fake import FakeAdapter, make_png
from creaengine.adapters.manual import ManualAdapter
from creaengine.registry import Capability, Registry
from creaengine.store import connect
from creaengine.worker import Worker
from creaengine.workspaces import add_workspace

OUT = "assets/images/t/out.png"


def caps(free_timeout=5.0, paid_timeout=5.0):
    return [Capability("fake.free", "fake", timeout_s=free_timeout, concurrency=100),
            Capability("fake.paid", "fake", cost="subscription", approval="required",
                       timeout_s=paid_timeout, concurrency=100),
            Capability("image.generate", "manual", timeout_s=3600.0)]


class SimulatedCrash(BaseException):
    """Not an Exception subclass: nothing may swallow it, like a real process death."""


class Env:
    def __init__(self, tmp_path: Path, *, capabilities=None, settle_s=0.0):
        self.tmp = tmp_path
        self.state_dir = tmp_path / "state"
        self.db = self.state_dir / "agentbridge.db"
        self.ws_path = tmp_path / "ws"
        for d in ("assets", "image-requests", "brand-kit"):
            (self.ws_path / d).mkdir(parents=True)
        self.conn = connect(self.db)
        self.ws = add_workspace(self.conn, self.ws_path, output_roots=("assets",), settle_s=settle_s)
        self.registry = Registry(capabilities or caps())
        self.store = tmp_path / "fake_store"
        self.offset = 0.0

    def clock(self):
        return time.time() + self.offset

    def worker(self, **kw) -> Worker:
        kw.setdefault("grace_s", 0.3)
        kw.setdefault("clock", self.clock)
        return Worker(self.db, self.registry,
                      {"fake": FakeAdapter(self.store), "manual": ManualAdapter()}, **kw)

    def submit(self, type_="fake.free", out=OUT, fake=None, spec=None, **kw):
        s = {"target_size": "64x64", **(spec or {})}
        if fake is not None:
            s["fake"] = fake
        job, dup = jobs.submit(self.conn, registry=self.registry, ws=self.ws, type_=type_, spec=s,
                               outputs=[out], clock=self.clock, **kw)
        return job

    def approve(self, job_id, ttl_s=3600.0):
        return jobs.approve(self.conn, job_id, registry=self.registry, approved_by="test",
                            ttl_s=ttl_s, clock=self.clock)

    def state(self, job_id):
        return jobs.get_job(self.conn, job_id)["state"]

    def job(self, job_id, events=0):
        return jobs.get_job(self.conn, job_id, events=events)

    def events(self, job_id):
        return [e["kind"] for e in self.job(job_id, events=100)["events"]]

    def tick_until(self, worker, job_id, states, n=12):
        for _ in range(n):
            if self.state(job_id) in states:
                return self.state(job_id)
            worker.tick()
        return self.state(job_id)

    def to_review(self, job_id, worker=None):
        w = worker or self.worker()
        st = self.tick_until(w, job_id, {"awaiting_review"})
        assert st == "awaiting_review", (st, self.job(job_id).get("error"))
        return w

    def to_promoting(self, job_id):
        w = self.to_review(job_id)
        jobs.review(self.conn, job_id, "accept", "ok", clock=self.clock)
        assert self.state(job_id) == "promoting"
        return w

    def png(self, w=64, h=64, **k):
        return make_png(w, h, **k)
