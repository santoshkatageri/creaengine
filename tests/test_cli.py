import json
import os
import subprocess
import sys

from creaengine import jobs
from helpers import Env


def ab(env, *args, stdin=None):
    e = {**os.environ, "AB_STATE_DIR": str(env.state_dir)}
    return subprocess.run([sys.executable, "-m", "creaengine", "--state-dir", str(env.state_dir), *args],
                          capture_output=True, text=True, env=e, input=stdin, timeout=60)


def test_approve_without_tty_is_refused_and_writes_no_approval(env):
    # the CLI in a subprocess needs the same registry: write capabilities.toml
    (env.state_dir / "capabilities.toml").write_text(
        '[[capability]]\nid="fake.paid"\nadapter="fake"\ncost="subscription"\napproval="required"\n')
    j = env.submit("fake.paid")
    for stdin in (None, f"{j['id'][-6:]}\n"):
        r = ab(env, "approve", j["id"], stdin=stdin)       # stdin piped => not a TTY
        assert r.returncode == 2 and "E_TTY_REQUIRED" in r.stderr
    assert env.conn.execute("SELECT COUNT(*) FROM approvals").fetchone()[0] == 0
    assert env.state(j["id"]) == "awaiting_approval"


def test_deny_allow_versioned_and_recover_also_require_tty(env):
    j = env.submit()
    for cmd in (["deny", j["id"]], ["allow-versioned", j["id"]], ["recover", j["id"], "--abandon"]):
        r = ab(env, *cmd)
        assert r.returncode == 2 and "E_TTY_REQUIRED" in r.stderr, cmd
    assert env.state(j["id"]) == "queued"


def test_workspace_add_scan_status_doctor_roundtrip(tmp_path):
    env = Env(tmp_path)
    ws2 = tmp_path / "ws2"; (ws2 / "image-requests").mkdir(parents=True); (ws2 / "assets").mkdir()
    (ws2 / "image-requests" / "a.md").write_text(
        "---\nid: A\nstatus: ready\ntype: image\noutput: assets/a.png\n---\n")
    before = sorted(p.name for p in ws2.rglob("*"))
    r = ab(env, "workspace", "add", str(ws2), "--output-root", "assets")
    assert r.returncode == 0, r.stderr
    r = ab(env, "scan", "--workspace", str(ws2))
    rows = json.loads(r.stdout)
    assert rows[0]["classification"] == "submittable"
    assert sorted(p.name for p in ws2.rglob("*")) == before            # scan wrote nothing there
    d = ab(env, "doctor")
    assert d.returncode == 0 and json.loads(d.stdout)["audit_chain_ok"] is True
