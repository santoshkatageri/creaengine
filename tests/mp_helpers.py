"""Module-level functions for multiprocessing 'spawn' workers."""
import sys

from creaengine import jobs
from creaengine.registry import Capability, Registry
from creaengine.store import connect
from creaengine.workspaces import get_workspace

REG = Registry([Capability("fake.free", "fake", concurrency=1000),
                Capability("fake.paid", "fake", cost="subscription", approval="required", concurrency=1000)])


def claim_all(db, wid):
    conn = connect(db)
    got = []
    while True:
        c = jobs.claim_next(conn, registry=REG, worker_id=wid)
        if c is None:
            return got
        got.append((c["job"]["id"], c["attempt"]["n"], c["attempt"]["approval_id"]))


def submit_same(db, ws_path, i):
    conn = connect(db)
    ws = get_workspace(conn, ws_path)
    job, dup = jobs.submit(conn, registry=REG, ws=ws, type_="fake.free", spec={"same": True},
                           outputs=["assets/images/t/same.png"])
    return job["id"], dup
