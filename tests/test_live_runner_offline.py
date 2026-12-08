"""Offline tests for docs/spike/codex-live/run_plan.py using a fake `codex` executable.
Nothing here contacts Codex, the network or any subscription."""
import json
import os
import stat
import sys
import textwrap
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "docs" / "spike" / "codex-live"))
import run_plan as rp  # noqa: E402

FAKE = textwrap.dedent('''\
    #!{py}
    import json, os, pathlib, sys
    if sys.argv[1:2] == ["--version"]:
        print("{ver}"); sys.exit(0)
    sys.stdin.read()
    mode = pathlib.Path(sys.argv[0] + ".mode").read_text().strip()
    gen = pathlib.Path(os.environ["HOME"]) / ".codex" / "generated_images"
    from PIL import Image
    def img(thread, name):
        d = gen / thread; d.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (1280, 720), (255, 255, 255)).save(d / name)
    def emit(o): print(json.dumps(o), flush=True)
    if mode != "no_thread":
        emit({{"type": "thread.started", "thread_id": "mine"}})
    if mode in ("own", "both", "two_own"):
        img("mine", "a.png")
    if mode == "two_own":
        img("mine", "b.png")
    if mode in ("unrelated", "no_thread", "both"):
        img("unrelated-thread", "other.png")      # another Codex job finishing at the same time
    emit({{"type": "turn.completed", "usage": {{"input_tokens": 1, "output_tokens": 1}}}})
''')


@pytest.fixture
def live(tmp_path, monkeypatch):
    home = tmp_path / "home"; home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(rp, "ROOT", tmp_path / "root")
    monkeypatch.setattr(rp, "GEN", home / ".codex" / "generated_images")
    script = tmp_path / "fake_codex"
    script.write_text(FAKE.format(py=sys.executable, ver=rp.EXPECTED_VERSION))
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setattr(rp, "CODEX", str(script))

    def go(mode, plan="dimensions", approve=True):
        Path(str(script) + ".mode").write_text(mode)
        if approve:
            rp.approval_path(plan).parent.mkdir(parents=True, exist_ok=True)
            rp.approval_path(plan).write_text(rp.plan_hash(plan))
        rp.run(plan)
        return json.loads((rp.ROOT / plan / "out" / "report.json").read_text())
    go.rp = rp
    return go


# ------------------------------------------------ 1. collection is restricted to the recorded thread

def test_image_from_an_unrelated_thread_is_never_credited(live):
    r = live("unrelated")
    assert r["verdict"]["result"].startswith("INCONCLUSIVE") and r["native_artifacts"] == []


def test_missing_thread_id_is_unresolved_even_if_images_appeared(live):
    r = live("no_thread")
    assert r["thread_id"] is None and r["native_artifacts"] == []
    assert r["verdict"]["result"].startswith("INCONCLUSIVE") and "thread" in r["verdict"]["result"].lower()


def test_only_the_recorded_threads_image_counts_when_both_exist(live):
    r = live("both")
    assert [a["path"].split("/")[-2] for a in r["native_artifacts"]] == ["mine"]
    assert r["verdict"]["result"] == "PASS"
    assert any("unrelated-thread" in p for p in r["ignored_new_images"])      # recorded, not used


def test_two_images_in_own_thread_are_multiple_candidates_not_newest(live):
    r = live("two_own")
    assert r["verdict"]["result"].startswith("INCONCLUSIVE: multiple")


def test_positive_control_own_thread_image_passes_dimensions(live):
    r = live("own")
    assert r["verdict"]["result"] == "PASS" and r["verdict"]["actual"] == "1280x720"


# ------------------------------------------------ 2. approval covers every execution setting

def test_env_allowlist_change_invalidates_approval_hash(monkeypatch):
    before = rp.plan_hash("transparency")
    monkeypatch.setattr(rp, "ENV_ALLOW", rp.ENV_ALLOW + ("OPENAI_API_KEY",))
    assert rp.plan_hash("transparency") != before


def test_runner_code_change_invalidates_approval_hash(monkeypatch):
    before = rp.plan_hash("transparency")
    monkeypatch.setattr(rp, "runner_sha256", lambda: "0" * 64)
    assert rp.plan_hash("transparency") != before


@pytest.mark.parametrize("plan,path", [("transparency", ("transparency", "min_transparent_fraction")),
                                       ("dimensions", ("dimensions", "width")),
                                       ("ref-input", ("ref-input", "palette_tolerance_rgb"))])
def test_acceptance_criteria_change_invalidates_approval_hash(monkeypatch, plan, path):
    before = rp.plan_hash(plan)
    crit = json.loads(json.dumps(rp.CRITERIA))
    crit[path[0]][path[1]] = 12345
    monkeypatch.setattr(rp, "CRITERIA", crit)
    assert rp.plan_hash(plan) != before


def test_manifest_lists_every_execution_setting(monkeypatch):
    m = rp.manifest("dimensions")
    for k in ("argv", "prompt", "timeout_s", "retries", "env_allowlist", "runner_sha256", "criteria",
              "criteria_sha256", "codex_version", "reference_sha256"):
        assert k in m, k


def test_run_refuses_when_environment_policy_changed_after_approval(live, monkeypatch):
    plan = "dimensions"
    rp.approval_path(plan).parent.mkdir(parents=True, exist_ok=True)
    rp.approval_path(plan).write_text(rp.plan_hash(plan))
    monkeypatch.setattr(rp, "ENV_ALLOW", rp.ENV_ALLOW + ("EXTRA",))
    with pytest.raises(SystemExit):
        rp.run(plan)
    assert not rp.ran_marker(plan).exists()                         # nothing was spawned or consumed


def test_run_is_single_shot_and_approval_is_consumed(live):
    live("own")
    assert not rp.approval_path("dimensions").exists()
    with pytest.raises(SystemExit):
        live("own", approve=True)                                   # RAN marker blocks a second invocation


def test_verdict_thresholds_come_from_the_hashed_criteria(monkeypatch):
    crit = json.loads(json.dumps(rp.CRITERIA)); crit["transparency"]["min_transparent_fraction"] = 0.99
    monkeypatch.setattr(rp, "CRITERIA", crit)
    art = {"decoded": True, "has_alpha": True, "transparent_fraction": 0.84, "corner_alpha": [0, 0, 0, 0]}
    m = {"status": "completed", "exit_code": 0, "native_artifacts": [art], "reference_unchanged": True}
    assert rp.judge("transparency", m)["result"].startswith("FAIL")
