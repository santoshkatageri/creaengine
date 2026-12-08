"""Rename to creaEngine: legacy records stay reachable; legacy names are retained."""
import json
import subprocess
import sys

import pytest

from creaengine import jobs, service
from creaengine.errors import AbError
from creaengine.registry import Registry
from creaengine.store import connect, default_state_dir
from creaengine.workspaces import get_workspace, add_workspace, workspace_keys


def moved(tmp_path):
    old, new = tmp_path / "old-ws", tmp_path / "new-ws"
    old.mkdir()
    conn = connect(tmp_path / "state" / "agentbridge.db")
    add_workspace(conn, old, settle_s=0)
    stored = str(old.resolve())
    job = service.submit_job(conn, Registry.default(), old, "image", {}, ["assets/a.png"])["job"]
    old.rename(new)
    old.symlink_to(new)
    return conn, old, new.resolve(), stored, job


def test_moved_workspace_needs_an_explicit_owner_entry(tmp_path):
    conn, old, new, stored, _ = moved(tmp_path)
    with pytest.raises(AbError):
        get_workspace(conn, new)                      # a symlink alone must not widen anything


def test_moved_workspace_keeps_its_records_without_rewriting_them(tmp_path):
    conn, old, new, stored, job = moved(tmp_path)
    (tmp_path / "state" / "workspace-moves.json").write_text(json.dumps({stored: str(new)}))
    assert get_workspace(conn, new).path == new
    assert get_workspace(conn, stored).path == new
    keys = workspace_keys(conn, new)
    assert stored in keys and str(new) in keys
    assert jobs.get_job(conn, job["id"])["workspace"] == stored
    assert [j["id"] for j in jobs.list_jobs(conn, workspace=keys)] == [job["id"]]


def test_repointed_old_path_is_refused(tmp_path):
    conn, old, new, stored, _ = moved(tmp_path)
    (tmp_path / "state" / "workspace-moves.json").write_text(json.dumps({stored: str(new)}))
    other = tmp_path / "other"
    other.mkdir()
    old.unlink()
    old.symlink_to(other)
    for path in (new, other):
        with pytest.raises(AbError):
            get_workspace(conn, path)


def test_legacy_state_names_are_retained(monkeypatch):
    monkeypatch.delenv("AB_STATE_DIR", raising=False)
    assert default_state_dir().name.lower() == "agentbridge"


@pytest.mark.parametrize("func,deprecated", [("main", False), ("legacy_main", True)])
def test_crea_is_primary_and_ab_warns(func, deprecated):
    r = subprocess.run([sys.executable, "-c", f"import sys; from creaengine.cli import {func} as f; "
                        "sys.argv=['x','--help']; f()"], capture_output=True, text=True)
    assert r.returncode == 0 and "usage: crea" in r.stdout
    assert ("deprecated" in r.stderr) is deprecated
