"""Independent worker process: leases jobs, runs adapters with timeout/cancel, settles outcomes.

Nothing here talks to the MCP client; closing Claude never affects a running job.
Spend-bearing outcomes that cannot be established become `outcome_unknown`, never a retry.
"""
from __future__ import annotations

import os
import socket
import threading
import time
from pathlib import Path

from . import jobs, pipeline, promote
from .adapters.base import Adapter, RunContext, RunResult
from .adapters.manual import ManualAdapter, poll_inbox
from .errors import AbError
from .registry import Registry
from .store import append_event, connect, tx
from .workspaces import get_workspace


class Worker:
    def __init__(self, db_path, registry: Registry, adapters: dict[str, Adapter] | None = None, *,
                 worker_id: str | None = None, lease_s: float = 60.0, poll_s: float = 0.5,
                 clock=time.time, hook=None, grace_s: float = 2.0, validator=None):
        self.db_path = str(db_path)
        self.conn = connect(db_path)
        self.registry = registry
        self.adapters = adapters if adapters is not None else {"manual": ManualAdapter()}
        self.worker_id = worker_id or f"{socket.gethostname()}:{os.getpid()}"
        self.lease_s, self.poll_s, self.clock, self.grace_s = lease_s, poll_s, clock, grace_s
        self.validator = validator
        self.hook = hook or (lambda point: None)      # test seam for crash injection

    # ------------------------------------------------------------ main loop
    def run_forever(self, stop: threading.Event) -> None:
        while not stop.is_set():
            if not self.tick()["activity"]:
                stop.wait(self.poll_s)

    def tick(self) -> dict:
        s = {"reaped": jobs.reap_expired(self.conn, registry=self.registry, clock=self.clock),
             "validated": [], "promoted": [], "polled": [], "ran": []}
        for j in jobs.list_jobs(self.conn, "validating", 100):
            ws = self._ws(j)
            if ws:
                pipeline.run_validation(self.conn, j["id"], ws, validator=self.validator, clock=self.clock)
                s["validated"].append(j["id"])
        for j in jobs.list_jobs(self.conn, "promoting", 100):
            if (j["error"] or {}).get("code", "").startswith(("E_PROMOTE", "E_OUTPUT")):
                continue                              # blocked: waits for the owner
            ws = self._ws(j)
            if ws:
                r = promote.promote_job(self.conn, j["id"], ws=ws, clock=self.clock, hook=self.hook)
                s["promoted"].append((j["id"], r["status"]))
        for j in jobs.list_jobs(self.conn, "needs_manual", 100):
            ws = self._ws(j)
            if ws and self.poll_manual(j, ws):
                s["polled"].append(j["id"])
        claim = jobs.claim_next(self.conn, registry=self.registry, worker_id=self.worker_id,
                                lease_s=self.lease_s, clock=self.clock)
        if claim:
            self.run_claim(claim)
            s["ran"].append(claim["job"]["id"])
        s["activity"] = bool(s["reaped"] or s["validated"] or s["promoted"] or s["polled"] or s["ran"])
        return s

    def _ws(self, job):
        try:
            return get_workspace(self.conn, job["workspace"])
        except AbError:
            return None

    # ------------------------------------------------------------ manual inbox
    def poll_manual(self, job: dict, ws) -> bool:
        res = poll_inbox(job, ws.path, settle_s=ws.settle_s, now=self.clock())
        att = self.conn.execute("SELECT id FROM attempts WHERE job_id=? AND state='waiting' "
                                "ORDER BY n DESC LIMIT 1", (job["id"],)).fetchone()
        if res["status"] == "ready" and att:
            out = pipeline.stage_candidates(self.conn, job["id"], att["id"], res["files"], ws,
                                            allow_rename=False, clock=self.clock)
            return out["status"] == "staged"
        if res["status"] == "unresolved":
            return self._note_unresolved(job["id"], res)
        return False

    def _note_unresolved(self, job_id: str, res: dict) -> bool:
        import json
        with tx(self.conn):
            last = self.conn.execute("SELECT data_json FROM job_events WHERE job_id=? AND "
                                     "kind='unresolved_candidates' ORDER BY seq DESC LIMIT 1", (job_id,)).fetchone()
            if last and json.loads(last["data_json"]) == res:
                return False
            append_event(self.conn, job_id, "unresolved_candidates", res, self.clock())
        return True

    # ------------------------------------------------------------ run one claim
    def run_claim(self, claim: dict) -> None:
        job, att, cap = claim["job"], claim["attempt"], claim["capability"]
        ws = self._ws(job)
        adapter = self.adapters.get(job["adapter"])
        if ws is None or adapter is None:
            with tx(self.conn):
                jobs.close_attempt(self.conn, att["id"], "not_started", {"reason": "no_adapter_or_workspace"}, self.clock)
                if cap.spend_bearing:
                    jobs._transition(self.conn, job["id"], "awaiting_approval", "dispatch_impossible", {}, self.clock)
                else:
                    jobs._transition(self.conn, job["id"], "failed", "dispatch_impossible", {}, self.clock,
                                     error=AbError("E_NO_CAPABILITY", "adapter or workspace unavailable").to_dict())
            return
        staging = pipeline.ensure_staging(ws.path, job["id"], att["n"])
        jobs.start_attempt(self.conn, att["id"], staging_dir=str(staging), clock=self.clock)
        self.hook("after_start")                      # a crash here leaves a `started` attempt
        cancel = threading.Event()
        ctx = RunContext(job=job, attempt=att, staging_dir=staging, workspace=ws.path,
                         deadline=self.clock() + cap.timeout_s, cancel_event=cancel,
                         report_thread_ref=lambda ref: self._report_ref(att["id"], ref),
                         clock=self.clock)
        result, exc, timed_out = self._execute(adapter, ctx, cap.timeout_s, att["id"], job["id"], cancel)
        # a cooperative "cancelled" result caused by our own timeout is a timeout, not an owner cancel
        cancelled = self._cancel_flag(job["id"]) or (
            not timed_out and result is not None and result.status == "cancelled")
        self._settle(job, att, cap, ws, result, exc, timed_out, cancelled)

    def _report_ref(self, att_id: str, ref: str) -> None:
        c = connect(self.db_path)            # adapter threads need their own connection
        try:
            jobs.set_thread_ref(c, att_id, ref, clock=self.clock)
        finally:
            c.close()

    def _cancel_flag(self, job_id: str) -> bool:
        r = self.conn.execute("SELECT cancel_requested FROM jobs WHERE id=?", (job_id,)).fetchone()
        return bool(r and r["cancel_requested"])

    def _execute(self, adapter, ctx, timeout_s, att_id, job_id, cancel):
        box: dict = {}

        def target():
            try:
                box["result"] = adapter.run(ctx)
            except BaseException as e:                # adapter crash is data, not a worker crash
                box["exc"] = e

        t = threading.Thread(target=target, daemon=True, name=f"adapter-{att_id}")
        t.start()
        deadline, last_hb, timed_out = time.monotonic() + timeout_s, time.monotonic(), False
        while t.is_alive():
            t.join(0.05)
            now = time.monotonic()
            if now - last_hb >= max(self.lease_s / 3, 0.1):
                jobs.heartbeat(self.conn, att_id, lease_s=self.lease_s, clock=self.clock)
                last_hb = now
            if self._cancel_flag(job_id):
                cancel.set()
            if now > deadline:
                timed_out = True
                cancel.set()
                break
        if t.is_alive():
            t.join(self.grace_s)
        return box.get("result"), box.get("exc"), timed_out

    # ------------------------------------------------------------ settle
    def _settle(self, job, att, cap, ws, result: RunResult | None, exc, timed_out, cancelled) -> None:
        spend = cap.spend_bearing
        jid, aid = job["id"], att["id"]
        if cancelled:
            with tx(self.conn):
                if spend:    # the harness may already have spent: do not pretend it was clean
                    jobs.close_attempt(self.conn, aid, "unknown", {"reason": "cancelled_while_running"}, self.clock)
                    jobs._transition(self.conn, jid, "outcome_unknown", "cancelled_outcome_unknown", {}, self.clock)
                else:
                    jobs.close_attempt(self.conn, aid, "cancelled", {}, self.clock)
                    self.conn.execute("UPDATE jobs SET cancel_requested=0 WHERE id=?", (jid,))
                    jobs._transition(self.conn, jid, "cancelled", "cancelled", {"staging_retained": True}, self.clock)
            return
        if timed_out or exc is not None or result is None or result.status in ("unknown",):
            reason = "timeout" if timed_out else ("adapter_exception" if exc is not None else "ambiguous_exit")
            self._unknown_or_retry(job, aid, spend, reason,
                                   str(exc) if exc else (result.message if result else ""))
            return
        st = result.status
        if st == "ok":
            out = pipeline.stage_candidates(self.conn, jid, aid, [Path(f) for f in result.files], ws,
                                            allow_rename=len(job["outputs"]) == 1, clock=self.clock)
            if out["status"] != "staged":              # extras / missing: explicit unresolved result
                with tx(self.conn):
                    jobs.close_attempt(self.conn, aid, "unknown", out, self.clock)
                    append_event(self.conn, jid, "recovery_unresolved", out, self.clock())
                    jobs._transition(self.conn, jid, "outcome_unknown", "outcome_unknown",
                                     {"reason": out["reason"]}, self.clock)
        elif st == "needs_manual":
            with tx(self.conn):
                jobs.close_attempt(self.conn, aid, "waiting", {"message": result.message}, self.clock)
                jobs._transition(self.conn, jid, "needs_manual", "needs_manual", {"message": result.message}, self.clock)
        elif st == "retryable":
            if spend:
                self._unknown_or_retry(job, aid, spend, "retryable_but_spend_bearing", result.message)
            else:
                self._retry_or_fail(job, aid, "E_ADAPTER_FAILED", result.message)
        else:                                          # terminal
            with tx(self.conn):
                jobs.close_attempt(self.conn, aid, "failed", {"message": result.message}, self.clock)
                jobs._transition(self.conn, jid, "failed", "adapter_terminal", {"message": result.message}, self.clock,
                                 error=AbError("E_ADAPTER_FAILED", result.message).to_dict())

    def _unknown_or_retry(self, job, aid, spend, reason, msg) -> None:
        if spend:
            with tx(self.conn):
                jobs.close_attempt(self.conn, aid, "unknown", {"reason": reason, "message": msg}, self.clock)
                jobs._transition(self.conn, job["id"], "outcome_unknown", "outcome_unknown",
                                 {"reason": reason}, self.clock)
        else:
            self._retry_or_fail(job, aid, "E_ADAPTER_TIMEOUT" if reason == "timeout" else "E_ADAPTER_FAILED", reason)

    def _retry_or_fail(self, job, aid, code, msg) -> None:
        cur = self.conn.execute("SELECT attempt,max_attempts FROM jobs WHERE id=?", (job["id"],)).fetchone()
        with tx(self.conn):
            jobs.close_attempt(self.conn, aid, "failed", {"code": code, "message": msg}, self.clock)
            if cur["attempt"] >= cur["max_attempts"]:
                jobs._transition(self.conn, job["id"], "failed", "retries_exhausted", {"last": code}, self.clock,
                                 error=AbError(code, msg, retryable=True).to_dict())
            else:
                jobs._transition(self.conn, job["id"], "queued", "retry_scheduled", {"after": code}, self.clock)


