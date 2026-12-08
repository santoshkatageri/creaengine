import os

import pytest

from creaengine import briefs, jobs, service
from creaengine.errors import AbError

GOOD = """---
id: IMG-001
status: ready
type: image
output: assets/images/t/out.png
aspect_ratio: 1:1
target_size: 64x64
---
# Brief
Prompt text.

## References
- `brand-kit/palette.md`
- `brand-kit/missing.png`
"""


def write(env, name, text):
    p = env.ws_path / "image-requests" / name
    p.write_text(text)
    return f"image-requests/{name}"


def test_ready_brief_becomes_job_with_hashed_inputs_and_unmodified_brief(env):
    (env.ws_path / "brand-kit" / "palette.md").write_text("#fff")
    rel = write(env, "a.md", GOOD)
    before = (env.ws_path / rel).read_bytes()
    r = service.submit_brief(env.conn, env.registry, str(env.ws_path), rel)
    job = r["job"] if "job" in r else r
    got = env.job(job["id"])
    assert got["outputs"] == ["assets/images/t/out.png"] and got["capability"] == "image.generate"
    assert rel in got["inputs"] and "brand-kit/palette.md" in got["inputs"]
    assert got["spec"]["references_missing"] == ["brand-kit/missing.png"]
    assert (env.ws_path / rel).read_bytes() == before                # never edits the brief


def test_duplicate_submission_is_idempotent_and_changed_brief_is_a_new_job(env):
    rel = write(env, "a.md", GOOD)
    a = service.submit_brief(env.conn, env.registry, str(env.ws_path), rel)
    b = service.submit_brief(env.conn, env.registry, str(env.ws_path), rel)
    ida = (a.get("job") or a)["id"]; idb = (b.get("job") or b)["id"]
    assert ida == idb and env.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1
    write(env, "a.md", GOOD.replace("Prompt text.", "Different prompt."))
    c = service.submit_brief(env.conn, env.registry, str(env.ws_path), rel)
    # first job still non-terminal and the brief changed: input hash differs -> distinct job
    assert (c.get("job") or c)["id"] != ida


@pytest.mark.parametrize("text,code", [
    (GOOD.replace("status: ready", "status: draft"), "E_BRIEF_NOT_READY"),
    (GOOD.replace("output: assets/images/t/out.png", "output: assets/images/t/{a,b}.png"), "E_BRIEF_BATCH"),
    (GOOD.replace("output: assets/images/t/out.png", "output: assets/images/t/*.png"), "E_BRIEF_BATCH"),
    (GOOD.replace("type: image", "type: weird"), "E_BRIEF_INVALID"),
    ("no front matter here", "E_BRIEF_INVALID"),
    ("---\nid: x\nstatus: ready\n", "E_BRIEF_INVALID"),                       # unterminated
    (GOOD.replace("output: assets/images/t/out.png\n", ""), "E_BRIEF_INVALID"),
])
def test_unsubmittable_briefs_are_rejected_with_specific_codes(env, text, code):
    rel = write(env, "bad.md", text)
    with pytest.raises(AbError) as e:
        service.submit_brief(env.conn, env.registry, str(env.ws_path), rel)
    assert e.value.code == code
    assert env.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0


def test_output_outside_output_roots_or_escaping_is_rejected(env):
    for out in ("../outside.png", "/etc/x.png", "brand-kit/x.png", "assets/../brand-kit/x.png"):
        rel = write(env, "e.md", GOOD.replace("assets/images/t/out.png", out))
        with pytest.raises(AbError):
            service.submit_brief(env.conn, env.registry, str(env.ws_path), rel)
    assert env.conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0


def test_brief_path_outside_brief_dirs_or_via_symlink_is_rejected(env, tmp_path):
    (tmp_path / "evil.md").write_text(GOOD)
    os.symlink(tmp_path / "evil.md", env.ws_path / "image-requests" / "link.md")
    for rel in ("../evil.md", "brand-kit/palette.md", "image-requests/link.md", "image-requests/nope.md"):
        with pytest.raises(AbError):
            service.submit_brief(env.conn, env.registry, str(env.ws_path), rel)


def test_scan_classifies_and_flags_existing_outputs_without_writing(env):
    write(env, "ok.md", GOOD)
    write(env, "draft.md", GOOD.replace("status: ready", "status: draft"))
    write(env, "batch.md", GOOD.replace("assets/images/t/out.png", "assets/images/t/<n>.png"))
    write(env, "junk.md", "just notes")
    out = env.ws_path / "assets/images/t/out.png"; out.parent.mkdir(parents=True); out.write_bytes(b"x")
    before = sorted(p.name for p in (env.ws_path / "image-requests").iterdir())
    rows = {r["path"].split("/")[-1]: r for r in briefs.scan(env.ws)}
    assert rows["ok.md"]["classification"] == "submittable" and rows["ok.md"]["output_exists"] is True
    assert rows["draft.md"]["classification"] == "not_ready"
    assert rows["batch.md"]["classification"] == "batch" and rows["junk.md"]["classification"] == "invalid"
    assert sorted(p.name for p in (env.ws_path / "image-requests").iterdir()) == before
    assert out.read_bytes() == b"x"
