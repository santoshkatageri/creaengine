"""Offline tests for the Codex CLI adapter using a FAKE `codex` executable.
No Codex, no network, no subscription usage. Live behaviour is only what earlier approved runs observed."""
import json
import os
import stat
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

import creaengine
from creaengine import jobs, recovery
from creaengine.adapters import codex as codex_mod
from creaengine.adapters.base import RunContext
from creaengine.adapters.codex import CodexCliAdapter, profile_fingerprint
from creaengine.adapters.manual import ManualAdapter
from creaengine.registry import Capability, Registry
from creaengine.worker import Worker
from helpers import Env, OUT

SRC = str(Path(creaengine.__file__).resolve().parents[1])
VERSION = "codex-cli 9.9.9-fake"

FAKE = textwrap.dedent('''\
    #!{py}
    import json, os, pathlib, subprocess, sys, time
    me = pathlib.Path(sys.argv[0])
    if sys.argv[1:2] == ["--version"]:
        print(pathlib.Path(str(me) + ".version").read_text().strip()); sys.exit(0)
    prompt = sys.stdin.read()
    with open(str(me) + ".calls", "a") as f:
        f.write(json.dumps({{"argv": sys.argv[1:], "cwd": os.getcwd(), "env": sorted(os.environ),
                            "prompt": prompt, "pid": os.getpid()}}) + "\\n")
    mode = pathlib.Path(str(me) + ".mode").read_text().strip()
    gen = pathlib.Path(str(me) + ".gen").read_text().strip()
    sys.path.insert(0, "{src}")
    from creaengine.adapters.fake import make_png
    def emit(o): print(json.dumps(o), flush=True)
    def put(thread, name, w=64, h=64, alpha=False, color=(0, 0, 255), where=None):
        d = pathlib.Path(where) if where else pathlib.Path(gen) / thread
        d.mkdir(parents=True, exist_ok=True)
        (d / name).write_bytes(make_png(w, h, alpha=alpha, color=color))
    def straggler():
        p = subprocess.Popen([sys.executable, "-c", "import os,time;"
            "open(r'%s.child','w').write(str(os.getpid()));time.sleep(120)" % me])
        time.sleep(0.4)
    if mode != "no_thread":
        emit({{"type": "thread.started", "thread_id": "T1"}})
    if mode == "own":
        put("T1", "gen.png")
    elif mode == "own_and_staging_copy":
        put("T1", "gen.png"); put(None, "copy.png", where=os.getcwd())
    elif mode == "two_own":
        put("T1", "a.png"); put("T1", "b.png", color=(255, 0, 0))
    elif mode == "unrelated":
        put("OTHER", "other.png")
    elif mode == "no_thread":
        put("OTHER", "other.png")
    elif mode == "big_rgb":
        put("T1", "gen.png", w=300, h=200)
    elif mode == "image_then_crash":
        put("T1", "gen.png"); sys.exit(1)
    elif mode == "crash":
        sys.exit(3)
    elif mode == "no_turn":
        put("T1", "gen.png")
    elif mode == "turn_failed":
        emit({{"type": "turn.failed", "error": {{"message": "boom"}}}}); sys.exit(0)
    elif mode == "own_with_straggler":
        put("T1", "gen.png"); straggler()
    elif mode == "stubborn":
        import signal; signal.signal(signal.SIGTERM, signal.SIG_IGN); straggler(); time.sleep(120)
    elif mode == "hang":
        straggler(); time.sleep(120)
    if mode not in ("crash", "turn_failed", "image_then_crash", "hang", "stubborn", "no_turn"):
        emit({{"type": "turn.completed", "usage": {{"input_tokens": 1, "output_tokens": 1}}}})
''')


class Rig:
    def __init__(self, tmp_path, *, timeout_s=10.0, expected_version=None):
        self.script = tmp_path / "fake_codex"
        self.script.write_text(FAKE.format(py=sys.executable, src=SRC))
        self.script.chmod(self.script.stat().st_mode | stat.S_IXUSR)
        self.gen = tmp_path / "gen"
        self.gen.mkdir()
        (tmp_path / "fake_codex.gen").write_text(str(self.gen))
        self.set_version(VERSION)
        self.mode("own")
        caps = [Capability("image.generate", "codex-cli", cost="subscription", approval="required",
                           timeout_s=timeout_s)]
        self.env = Env(tmp_path, capabilities=caps)
        self.expected_version = expected_version
        self.adapter = self.make_adapter()

    def make_adapter(self, **kw):
        kw.setdefault("expected_version", self.expected_version)
        return CodexCliAdapter(binary=self.script, generated_dir=self.gen, kill_grace_s=0.3, **kw)

    def mode(self, m):
        Path(str(self.script) + ".mode").write_text(m)

    def set_version(self, v):
        Path(str(self.script) + ".version").write_text(v)

    def calls(self):
        p = Path(str(self.script) + ".calls")
        return [json.loads(l) for l in p.read_text().splitlines()] if p.exists() else []

    def child_pid(self):
        p = Path(str(self.script) + ".child")
        return int(p.read_text()) if p.exists() else None

    def worker(self, adapter=None):
        e = self.env
        return Worker(e.db, e.registry, {"codex-cli": adapter or self.adapter, "manual": ManualAdapter()},
                      clock=e.clock, grace_s=3.0)

    def submit(self, **spec):
        return self.env.submit("image.generate", spec={"target_size": "64x64", **spec})

    def run_worker_thread(self):
        t = threading.Thread(target=lambda: self.worker().tick(), daemon=True)
        t.start()
        return t


@pytest.fixture
def rig(tmp_path):
    return Rig(tmp_path)


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    # a zombie still answers kill(0): treat as dead
    try:
        return "Z" not in os.popen(f"ps -o stat= -p {pid}").read()
    except OSError:
        return True


def wait_for(cond, timeout=8.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


def drive(rig, jid, states=("awaiting_review", "outcome_unknown", "failed", "awaiting_approval")):
    w = rig.worker()
    return rig.env.tick_until(w, jid, set(states))


# ------------------------------------------------------------------ classification and approval stay mandatory

def test_codex_cannot_be_classified_free_or_auto():
    with pytest.raises(ValueError):
        Capability("image.generate", "codex-cli", cost="free")
    with pytest.raises(ValueError):
        Capability("image.generate", "codex-cli", cost="subscription", approval="auto")


def test_unapproved_job_never_spawns_codex(rig):
    j = rig.submit()
    rig.worker().tick(); rig.worker().tick()
    assert rig.env.state(j["id"]) == "awaiting_approval" and rig.calls() == []


def test_changing_the_adapter_execution_profile_invalidates_approval(rig, monkeypatch):
    j = rig.submit()
    rig.env.approve(j["id"])
    monkeypatch.setattr(codex_mod, "ENV_ALLOW", codex_mod.ENV_ALLOW + ("OPENAI_API_KEY",))
    rig.worker().tick()
    assert rig.env.state(j["id"]) == "awaiting_approval" and rig.calls() == []
    assert "approval_invalidated" in rig.env.events(j["id"])


def test_options_binary_and_version_are_part_of_the_approval_hash():
    a = Capability("image.generate", "codex-cli", cost="subscription", approval="required",
                   options=(("binary", "/a"),))
    b = Capability("image.generate", "codex-cli", cost="subscription", approval="required",
                   options=(("binary", "/b"),))
    job = {"workspace": "w", "type": "image", "spec": {}, "outputs": ["x"], "inputs": {}, "source": None, "policy": {}}
    assert jobs.compute_job_hash(job, a) != jobs.compute_job_hash(job, b)
    assert profile_fingerprint({"binary": "/a"}) != profile_fingerprint({"binary": "/b"})


# ------------------------------------------------------------------ dispatch, thread id, collection, staging, validation

def test_happy_path_dispatch_collect_stage_validate_review(rig):
    e = rig.env
    j = rig.submit()
    e.approve(j["id"])
    assert drive(rig, j["id"]) == "awaiting_review"
    got = e.job(j["id"])
    att = got["attempts"][0]
    assert att["thread_ref"] == "T1" and att["state"] == "finished" and len(got["attempts"]) == 1
    art = got["artifacts"][0]
    produced = (rig.gen / "T1" / "gen.png").read_bytes()
    assert Path(art["staged_path"]).read_bytes() == produced                  # unmodified bytes
    assert (rig.gen / "T1" / "gen.png").exists()                              # harness store copied, not moved
    assert art["width"] == 64 and not (e.ws_path / OUT).exists()              # nothing promoted before review
    (call,) = rig.calls()
    a = call["argv"]
    assert a[0] == "exec" and "--json" in a and "--ephemeral" in a and "--ignore-user-config" in a
    assert a[a.index("--sandbox") + 1] == "workspace-write"
    assert Path(a[a.index("--cd") + 1]) == Path(att["staging_dir"]) == Path(call["cwd"])
    assert a[-1] == "-" and "--image" not in a
    assert not {"--dangerously-bypass-approvals-and-sandbox", "--yolo"} & set(a)
    last = Path(a[a.index("-o") + 1])
    assert Path(att["staging_dir"]) not in last.parents                       # logs never pollute staging
    assert "not guaranteed" in call["prompt"] and "gen.png".replace("gen", "out") in call["prompt"]


def test_environment_is_scrubbed(rig, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret"); monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "x")
    j = rig.submit(); rig.env.approve(j["id"]); drive(rig, j["id"])
    (call,) = rig.calls()
    assert not {"OPENAI_API_KEY", "AWS_SECRET_ACCESS_KEY"} & set(call["env"])
    assert set(call["env"]) <= set(codex_mod.ENV_ALLOW) | {"__CF_USER_TEXT_ENCODING", "LC_CTYPE", "PWD", "SHLVL", "_"}


def test_thread_id_is_persisted_while_the_process_is_still_running(rig):
    rig.mode("hang")
    j = rig.submit(); rig.env.approve(j["id"])
    t = rig.run_worker_thread()
    assert wait_for(lambda: rig.env.job(j["id"])["attempts"] and rig.env.job(j["id"])["attempts"][0]["thread_ref"] == "T1")
    assert rig.env.state(j["id"]) == "running"                                # persisted before any outcome
    jobs.cancel(rig.env.conn, j["id"], clock=rig.env.clock)
    t.join(10)


def test_reference_images_are_passed_first_and_checked(rig):
    ref = rig.env.ws_path / "brand-kit" / "ref.png"
    ref.write_bytes(rig.env.png())
    j = rig.env.submit("image.generate", spec={"target_size": "64x64", "references": ["brand-kit/ref.png"]},
                       inputs={"brand-kit/ref.png": jobs.sha256_file(ref)})
    rig.env.approve(j["id"]); drive(rig, j["id"])
    (call,) = rig.calls()
    a = call["argv"]
    assert a[1] == "--image" and a[2] == str(ref.resolve()) and a[3] == "--sandbox"   # variadic flag first


def test_reference_escaping_the_workspace_is_refused_before_spawn(rig, tmp_path):
    (tmp_path / "secret.png").write_bytes(b"x")
    j = rig.submit(references=["../secret.png"]); rig.env.approve(j["id"])
    assert drive(rig, j["id"]) == "failed" and rig.calls() == []


def test_image_in_another_thread_is_never_credited(rig):
    rig.mode("unrelated")
    j = rig.submit(); rig.env.approve(j["id"])
    assert drive(rig, j["id"]) == "outcome_unknown"
    got = rig.env.job(j["id"])
    assert got["artifacts"] == []
    ev = [e for e in rig.env.job(j["id"], events=50)["events"] if e["kind"] == "recovery_unresolved"]
    assert json.loads(ev[-1]["data_json"])["reason"] == "no_candidates"


def test_two_images_in_own_thread_are_unresolved_not_newest(rig):
    rig.mode("two_own")
    j = rig.submit(); rig.env.approve(j["id"])
    assert drive(rig, j["id"]) == "outcome_unknown"
    ev = [e for e in rig.env.job(j["id"], events=50)["events"] if e["kind"] == "recovery_unresolved"]
    assert json.loads(ev[-1]["data_json"])["reason"] == "multiple_candidates"
    assert rig.env.job(j["id"])["artifacts"] == []


def test_missing_thread_id_is_unresolved_even_if_an_image_appeared(rig):
    rig.mode("no_thread")
    j = rig.submit(); rig.env.approve(j["id"])
    assert drive(rig, j["id"]) == "outcome_unknown"
    assert rig.env.job(j["id"])["artifacts"] == [] and rig.env.job(j["id"])["attempts"][0]["thread_ref"] is None


def test_same_bytes_in_thread_dir_and_staging_are_one_candidate(rig):
    rig.mode("own_and_staging_copy")
    j = rig.submit(); rig.env.approve(j["id"])
    assert drive(rig, j["id"]) == "awaiting_review"


# ------------------------------------------------------------------ unverified capabilities are never "fixed"

def test_wrong_dimensions_fail_validation_and_are_never_resized(rig):
    rig.mode("big_rgb")                                                        # 300x200 RGB; job wants 64x64
    j = rig.submit(); rig.env.approve(j["id"])
    assert drive(rig, j["id"], ("failed", "awaiting_review")) == "failed"
    got = rig.env.job(j["id"])
    art = got["artifacts"][0]
    assert (art["width"], art["height"]) == (300, 200)                         # recorded as produced
    assert Path(art["staged_path"]).read_bytes() == (rig.gen / "T1" / "gen.png").read_bytes()
    assert not (rig.env.ws_path / OUT).exists()


def test_missing_transparency_fails_validation_and_background_is_not_removed(rig):
    rig.mode("own")                                                            # opaque RGB
    j = rig.submit(alpha=True); rig.env.approve(j["id"])
    assert drive(rig, j["id"], ("failed", "awaiting_review")) == "failed"
    art = rig.env.job(j["id"])["artifacts"][0]
    assert art["has_alpha"] == 0
    assert Path(art["staged_path"]).read_bytes() == (rig.gen / "T1" / "gen.png").read_bytes()


def test_run_reports_unverified_capabilities(rig, tmp_path):
    j = rig.submit(); rig.env.approve(j["id"]); drive(rig, j["id"])
    rep = json.loads(next((rig.env.ws_path / ".agentbridge" / "logs").rglob("report.json")).read_text())
    assert set(rep["unverified"]) == {"exact_dimensions", "transparency"} and rep["thread_id"] == "T1"


# ------------------------------------------------------------------ ambiguity: outcome_unknown, zero automatic retries

@pytest.mark.parametrize("mode", ["crash", "turn_failed", "image_then_crash", "no_turn"])
def test_ambiguous_exit_is_outcome_unknown_with_no_retry(rig, mode):
    rig.mode(mode)
    j = rig.submit(); rig.env.approve(j["id"])
    assert drive(rig, j["id"]) == "outcome_unknown"
    w = rig.worker()
    for _ in range(4):
        w.tick()
    got = rig.env.job(j["id"])
    assert got["state"] == "outcome_unknown" and len(got["attempts"]) == 1 and len(rig.calls()) == 1
    assert got["attempts"][0]["state"] == "unknown"


def test_unusable_binary_or_version_mismatch_starts_nothing(tmp_path):
    r = Rig(tmp_path, expected_version="codex-cli 1.0.0")                      # fake reports 9.9.9
    j = r.submit(); r.env.approve(j["id"])
    drive(r, j["id"])
    assert r.calls() == [] and r.env.state(j["id"]) == "failed"
    assert r.adapter.preflight()["reason"] == "version_mismatch"
    missing = r.make_adapter(expected_version=None)
    missing.binary = str(tmp_path / "nope")
    assert missing.preflight() == {"ok": False, "reason": "binary_unavailable", "binary": missing.binary}


def test_preflight_is_version_only(rig):
    assert rig.adapter.preflight() == {"ok": True, "version": VERSION} and rig.calls() == []


# ------------------------------------------------------------------ cancellation, timeout, process cleanup

def test_cancel_kills_process_group_and_leaves_outcome_unknown(rig):
    rig.mode("hang")
    j = rig.submit(); rig.env.approve(j["id"])
    t = rig.run_worker_thread()
    assert wait_for(lambda: rig.child_pid() is not None)
    pid = rig.child_pid()
    assert alive(pid)
    jobs.cancel(rig.env.conn, j["id"], clock=rig.env.clock)
    t.join(10)
    assert not t.is_alive()
    got = rig.env.job(j["id"])
    assert got["state"] == "outcome_unknown"                                   # subscription may already be used
    assert got["attempts"][0]["state"] == "unknown" and len(got["attempts"]) == 1
    assert wait_for(lambda: not alive(pid)), "descendant process survived cancel"


def test_timeout_kills_process_group_and_is_not_retried(tmp_path):
    r = Rig(tmp_path, timeout_s=1.0)
    r.mode("hang")
    j = r.submit(); r.env.approve(j["id"])
    w = r.worker()
    t0 = time.time()
    r.env.tick_until(w, j["id"], {"outcome_unknown"}, n=3)
    assert time.time() - t0 < 8
    pid = r.child_pid()
    assert r.env.state(j["id"]) == "outcome_unknown" and pid is not None
    assert wait_for(lambda: not alive(pid)), "descendant process survived timeout"
    for _ in range(3):
        w.tick()
    assert len(r.env.job(j["id"])["attempts"]) == 1 and len(r.calls()) == 1


def test_stragglers_are_cleaned_up_even_after_a_normal_exit(rig):
    rig.mode("own_with_straggler")
    j = rig.submit(); rig.env.approve(j["id"])
    assert drive(rig, j["id"]) == "awaiting_review"
    pid = rig.child_pid()
    assert pid is not None and wait_for(lambda: not alive(pid))


def test_adapter_run_kills_group_when_cancelled_directly(rig, tmp_path):
    rig.mode("hang")
    ws = rig.env.ws_path
    staging = ws / ".agentbridge" / "staging" / "jobx" / "1"; staging.mkdir(parents=True)
    seen = []
    ev = threading.Event()
    ctx = RunContext(job={"id": "jobx", "spec": {}, "outputs": ["assets/images/t/out.png"], "inputs": {},
                          "source": None},
                     attempt={"n": 1}, staging_dir=staging, workspace=ws, deadline=time.time() + 30,
                     cancel_event=ev, report_thread_ref=seen.append)
    res = {}
    t = threading.Thread(target=lambda: res.update(r=rig.adapter.run(ctx)), daemon=True)
    t.start()
    assert wait_for(lambda: seen == ["T1"]), "thread id must be reported while the process is alive"
    assert t.is_alive() and wait_for(lambda: rig.child_pid() is not None)
    ev.set(); t.join(8)
    assert res["r"].status == "cancelled" and wait_for(lambda: not alive(rig.child_pid()))


# ------------------------------------------------------------------ restart recovery (no live usage)

def test_reconcile_after_crash_adopts_the_single_thread_image_without_a_new_run(rig):
    rig.mode("image_then_crash")
    j = rig.submit(); rig.env.approve(j["id"])
    assert drive(rig, j["id"]) == "outcome_unknown"
    res = recovery.reconcile(rig.env.conn, j["id"], adapters={"codex-cli": rig.make_adapter()},
                             ws=rig.env.ws, clock=rig.env.clock)
    assert res["status"] == "staged"
    assert drive(rig, j["id"]) == "awaiting_review"
    assert len(rig.calls()) == 1 and len(rig.env.job(j["id"])["attempts"]) == 1


def test_reconcile_reports_no_candidates_after_a_crash_without_an_image(rig):
    rig.mode("crash")
    j = rig.submit(); rig.env.approve(j["id"])
    assert drive(rig, j["id"]) == "outcome_unknown"
    res = recovery.reconcile(rig.env.conn, j["id"], adapters={"codex-cli": rig.make_adapter()},
                             ws=rig.env.ws, clock=rig.env.clock)
    assert res["status"] == "unresolved" and res["reason"] == "no_candidates"


def test_worker_death_mid_run_becomes_outcome_unknown_then_reconciles(rig):
    """A worker that dies after start leaves a `started` attempt with a recorded thread; the next
    worker must not re-spawn Codex (spend-bearing) and recovery finds the image by thread id."""
    e = rig.env
    j = rig.submit(); e.approve(j["id"])
    reg = e.registry
    claim = jobs.claim_next(e.conn, registry=reg, worker_id="dead-worker", lease_s=5, clock=e.clock)
    aid = claim["attempt"]["id"]
    jobs.start_attempt(e.conn, aid, staging_dir=str(e.ws_path / ".agentbridge" / "staging" / j["id"] / "1"),
                       clock=e.clock)
    jobs.set_thread_ref(e.conn, aid, "T1", clock=e.clock)
    (rig.gen / "T1").mkdir(); (rig.gen / "T1" / "gen.png").write_bytes(e.png())
    e.offset = 100.0                                                           # lease long expired
    w = rig.worker()
    for _ in range(3):
        w.tick()
    assert e.state(j["id"]) == "outcome_unknown" and rig.calls() == []         # never respawned
    res = recovery.reconcile(e.conn, j["id"], adapters={"codex-cli": rig.make_adapter()}, ws=e.ws, clock=e.clock)
    assert res["status"] == "staged"


def test_collect_rejects_unsafe_thread_refs_and_symlinked_dirs(rig, tmp_path):
    (rig.gen / "T1").mkdir(); (rig.gen / "T1" / "a.png").write_bytes(b"x")
    ad = rig.adapter
    assert [p.name for p in ad.collect("T1", {})] == ["a.png"]
    for bad in ("", ".", "..", "../T1", "T1/x", None):
        assert ad.collect(bad, {}) == []
    outside = tmp_path / "outside"; outside.mkdir(); (outside / "z.png").write_bytes(b"x")
    os.symlink(outside, rig.gen / "LINK")
    assert ad.collect("LINK", {}) == []
    os.symlink(outside / "z.png", rig.gen / "T1" / "s.png")
    assert [p.name for p in ad.collect("T1", {})] == ["a.png"]                 # symlinked file ignored


# ------------------------------------------------------------------ configuration wiring

def test_registry_loads_codex_options_and_cli_builds_the_adapter(tmp_path):
    from creaengine.cli import _adapters
    toml = tmp_path / "capabilities.toml"
    toml.write_text(textwrap.dedent('''
        [[capability]]
        id = "image.generate"
        adapter = "codex-cli"
        cost = "subscription"
        approval = "required"
        timeout_s = 300
        [capability.options]
        binary = "/x/codex"
        expected_version = "codex-cli 0.173.0-alpha.4.1"
    '''))
    reg = Registry.load(toml)
    ad = _adapters(tmp_path, reg)["codex-cli"]
    assert ad.binary == "/x/codex" and ad.expected_version == "codex-cli 0.173.0-alpha.4.1"
    assert "codex-cli" not in _adapters(tmp_path, Registry.default())          # opt-in only
    bad = tmp_path / "bad.toml"
    bad.write_text('[[capability]]\nid="image.generate"\nadapter="codex-cli"\ncost="free"\n')
    with pytest.raises(ValueError):
        Registry.load(bad)


def test_process_ignoring_sigterm_is_still_killed(tmp_path):
    r = Rig(tmp_path, timeout_s=1.0)
    r.mode("stubborn")
    j = r.submit(); r.env.approve(j["id"])
    w = r.worker()
    r.env.tick_until(w, j["id"], {"outcome_unknown"}, n=3)
    pid = r.child_pid()
    assert r.env.state(j["id"]) == "outcome_unknown" and pid is not None
    assert wait_for(lambda: not alive(pid)), "SIGTERM-ignoring descendant survived"


def test_rules_allow_the_image_tools_own_save_location_and_are_approval_bound(monkeypatch):
    from creaengine.adapters import codex
    assert "default save location is expected" in codex.RULES
    assert "write only inside the current directory" not in codex.RULES
    before = codex.profile_fingerprint({})
    monkeypatch.setattr(codex, "RULES", codex.RULES + " x")
    assert codex.profile_fingerprint({}) != before
