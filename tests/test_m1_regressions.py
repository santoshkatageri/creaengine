"""Regression tests for four reproduced M1 defects (each failed before its fix)."""
import asyncio
import json
import os
import struct
import zlib

import pytest
from fastmcp import Client

from creaengine import jobs, promote, recovery
from creaengine.adapters.fake import FakeAdapter, make_png
from creaengine.server import create_server
from creaengine.validate import validate_artifact
from creaengine.workspaces import add_workspace
from helpers import OUT, SimulatedCrash

PAID = "assets/images/t/p.png"


# ---------------------------------------------------------------- 1. staging symlink overwrite

def ambiguous_job(env, mode="store_only"):
    j = env.submit("fake.paid", out=PAID, fake={"mode": mode})
    env.approve(j["id"])
    w = env.worker()
    for _ in range(3):
        w.tick()
    assert env.state(j["id"]) == "outcome_unknown"
    return j["id"], w


def reconcile(env, jid):
    return recovery.reconcile(env.conn, jid, adapters={"fake": FakeAdapter(env.store)}, ws=env.ws, clock=env.clock)


@pytest.mark.parametrize("target", ["existing", "dangling"])
def test_symlink_at_staged_destination_cannot_redirect_the_copy_outside_workspace(env, tmp_path, target):
    jid, _ = ambiguous_job(env)
    att = env.job(jid)["attempts"][0]
    victim = tmp_path / "outside" / "victim.txt"
    victim.parent.mkdir()
    if target == "existing":
        victim.write_bytes(b"PRECIOUS")
    os.symlink(victim, os.path.join(att["staging_dir"], "p.png"))
    res = reconcile(env, jid)
    assert res["status"] == "unresolved"
    assert victim.read_bytes() == b"PRECIOUS" if target == "existing" else not victim.exists()
    assert env.state(jid) == "outcome_unknown" and env.job(jid)["artifacts"] == []


def test_staging_never_follows_a_symlinked_staging_directory(env, tmp_path):
    jid, _ = ambiguous_job(env)
    att = env.job(jid)["attempts"][0]
    outside = tmp_path / "elsewhere"; outside.mkdir()
    os.rename(att["staging_dir"], tmp_path / "moved")
    os.symlink(outside, att["staging_dir"])
    res = reconcile(env, jid)
    assert res["status"] == "unresolved" or env.state(jid) == "outcome_unknown"
    assert os.listdir(outside) == []


def test_restaging_identical_content_is_still_idempotent(env):
    jid, w = ambiguous_job(env)
    assert reconcile(env, jid)["status"] == "staged"
    assert env.tick_until(w, jid, {"awaiting_review"}) == "awaiting_review"


# ---------------------------------------------------------------- 2. MCP workspace scoping

def two_workspaces(env, tmp_path):
    other = tmp_path / "wsB"
    (other / "assets").mkdir(parents=True); (other / "image-requests").mkdir()
    wsb = add_workspace(env.conn, other, output_roots=("assets",))
    job_b, _ = jobs.submit(env.conn, registry=env.registry, ws=wsb, type_="fake.free",
                           spec={"target_size": "64x64"}, outputs=["assets/b.png"], clock=env.clock)
    return job_b


def call(srv, name, args):
    async def go():
        async with Client(srv) as c:
            return await c.call_tool(name, args)
    return asyncio.run(go())


@pytest.mark.parametrize("tool,args", [("get_job", {}), ("wait_job", {"timeout_s": 0.1}),
                                       ("cancel_job", {}), ("review", {"decision": "accept"})])
def test_server_for_workspace_a_cannot_touch_workspace_b_jobs(env, tmp_path, tool, args):
    job_b = two_workspaces(env, tmp_path)
    srv = create_server(env.db, env.ws_path, env.registry)             # configured for workspace A
    with pytest.raises(Exception) as e:
        call(srv, tool, {"id": job_b["id"], **args})
    assert "E_NOT_FOUND" in str(e.value)                              # existence is not disclosed
    after = env.job(job_b["id"])
    assert after["state"] == "queued" and not after.get("cancel_requested")


def test_list_jobs_only_returns_this_workspaces_jobs(env, tmp_path):
    job_b = two_workspaces(env, tmp_path)
    mine = env.submit()
    r = call(create_server(env.db, env.ws_path, env.registry), "list_jobs", {})
    ids = {x["id"] for x in (r.data if r.data is not None else json.loads(r.content[0].text))}
    assert mine["id"] in ids and job_b["id"] not in ids


def test_server_still_serves_its_own_workspace(env):
    j = env.submit()
    r = call(create_server(env.db, env.ws_path, env.registry), "get_job", {"id": j["id"]})
    assert (r.data or json.loads(r.content[0].text))["id"] == j["id"]


# ---------------------------------------------------------------- 3. image integrity / transparency

def v(path, **k):
    return validate_artifact(path, output_rel=k.pop("rel", "assets/a.png"), size=k.pop("size", None),
                             alpha=k.pop("alpha", False), max_bytes=10**7)


def test_truncated_png_header_only_is_not_valid(tmp_path):
    p = tmp_path / "a.png"; p.write_bytes(make_png(64, 64)[:33])              # signature + IHDR only
    r = v(p)
    assert not r.ok and "decodes" in [f["check"] for f in r.failures]


def test_png_with_corrupt_pixel_data_is_not_valid(tmp_path):
    good = bytearray(make_png(64, 64)); good[-20] ^= 0xFF                      # damage IDAT / CRC
    p = tmp_path / "a.png"; p.write_bytes(bytes(good))
    assert "decodes" in [f["check"] for f in v(p).failures]


def test_png_missing_iend_is_not_valid(tmp_path):
    p = tmp_path / "a.png"; p.write_bytes(make_png(64, 64)[:-12])
    assert not v(p).ok


def test_truncated_jpeg_and_webp_are_not_valid(tmp_path):
    from PIL import Image
    import io
    for fmt, ext in (("JPEG", "jpg"), ("WEBP", "webp")):
        buf = io.BytesIO(); Image.effect_noise((64, 64), 80).convert("RGB").save(buf, fmt)
        p = tmp_path / f"a.{ext}"; p.write_bytes(buf.getvalue()[: len(buf.getvalue()) // 2])
        assert not v(p, rel=f"assets/a.{ext}").ok, fmt


def test_valid_images_still_pass_with_decoded_dimensions(tmp_path):
    p = tmp_path / "a.png"; p.write_bytes(make_png(1280, 720))
    r = v(p, size=(1280, 720))
    assert r.ok and (r.facts["width"], r.facts["height"]) == (1280, 720) and r.facts["decoded"] is True


def test_alpha_channel_alone_is_not_transparency(tmp_path):
    p = tmp_path / "a.png"; p.write_bytes(make_png(16, 16, alpha=True, a=255))   # RGBA, fully opaque
    r = v(p, alpha=True)
    assert r.facts["has_alpha"] is True and r.facts["transparent_pixels"] is False
    assert [f["check"] for f in r.failures] == ["transparent_pixels"]


def test_real_transparent_pixels_satisfy_alpha_requirement(tmp_path):
    p = tmp_path / "a.png"; p.write_bytes(make_png(16, 16, alpha=True, a=0))
    r = v(p, alpha=True)
    assert r.ok and r.facts["transparent_pixels"] is True


def test_palette_png_with_trns_transparency_is_detected(tmp_path):
    from PIL import Image
    im = Image.new("P", (8, 8), 0); im.putpalette([0, 0, 0, 255, 0, 0]); im.info["transparency"] = 0
    p = tmp_path / "a.png"; im.save(p, transparency=0)
    assert v(p, alpha=True).ok


# ---------------------------------------------------------------- 4. promotion recovery

def ready(env):
    j = env.submit(fake={"color": (1, 2, 3)})
    env.to_promoting(j["id"])
    return j["id"]


def final(env):
    return env.ws_path / OUT


def crash_after_record(env, jid):
    def hook(p):
        if p == "after_record":
            raise SimulatedCrash(p)
    with pytest.raises(SimulatedCrash):
        promote.promote_job(env.conn, jid, ws=env.ws, clock=env.clock, hook=hook)
    assert env.job(jid)["artifacts"][0]["state"] == "promoted" and final(env).exists()


def test_recovery_restores_final_from_staging_when_final_vanished_after_record(env):
    jid = ready(env)
    want = open(env.job(jid)["artifacts"][0]["staged_path"], "rb").read()
    crash_after_record(env, jid)
    final(env).unlink()                                               # last surviving copy is staging
    r = promote.promote_job(env.conn, jid, ws=env.ws, clock=env.clock)
    assert r["status"] == "succeeded" and final(env).read_bytes() == want


def test_recovery_never_reports_success_with_no_copy_anywhere(env):
    jid = ready(env)
    crash_after_record(env, jid)
    final(env).unlink(); os.unlink(env.job(jid)["artifacts"][0]["staged_path"])
    r = promote.promote_job(env.conn, jid, ws=env.ws, clock=env.clock)
    assert r["status"] == "blocked" and r["error"]["code"] == "E_PROMOTE_LOST"
    assert env.state(jid) == "promoting"


def test_recovery_keeps_staging_when_final_was_replaced_by_foreign_content(env):
    jid = ready(env)
    crash_after_record(env, jid)
    final(env).unlink(); final(env).write_bytes(b"FOREIGN")
    staged = env.job(jid)["artifacts"][0]["staged_path"]
    r = promote.promote_job(env.conn, jid, ws=env.ws, clock=env.clock)
    assert r["status"] == "blocked" and final(env).read_bytes() == b"FOREIGN"
    assert os.path.exists(staged) and env.state(jid) == "promoting"


def test_recovery_only_cleans_staging_after_verifying_final(env):
    jid = ready(env)
    staged = env.job(jid)["artifacts"][0]["staged_path"]
    crash_after_record(env, jid)
    assert os.path.exists(staged)                                     # not yet cleaned
    assert promote.promote_job(env.conn, jid, ws=env.ws, clock=env.clock)["status"] == "succeeded"
    assert not os.path.exists(staged) and final(env).exists()


# ---------------------------------------------------------------- 5. malformed images never crash validation

def _png_with_ihdr(payload: bytes) -> bytes:
    body = b"IHDR" + payload
    return (b"\x89PNG\r\n\x1a\n" + struct.pack(">I", len(payload)) + body
            + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF))


@pytest.mark.parametrize("payload", [b"", b"abcd", b"\x00" * 7, b"\x00" * 12])
def test_png_with_undersized_or_bad_ihdr_returns_failed_validation(tmp_path, payload):
    p = tmp_path / "a.png"; p.write_bytes(_png_with_ihdr(payload))
    r = v(p)                                                       # must not raise
    assert not r.ok and "decodes" in [f["check"] for f in r.failures]


def test_every_truncation_and_bitflip_of_valid_images_returns_a_result(tmp_path):
    import io, random
    from PIL import Image
    samples = {"png": make_png(32, 24)}
    for fmt in ("JPEG", "WEBP"):
        buf = io.BytesIO(); Image.effect_noise((32, 24), 60).convert("RGB").save(buf, fmt)
        samples[fmt.lower().replace("jpeg", "jpg")] = buf.getvalue()
    rng = random.Random(1234)
    for ext, data in samples.items():
        p = tmp_path / f"a.{ext}"
        for n in range(0, len(data), max(1, len(data) // 150)):    # truncations
            p.write_bytes(data[:n])
            if n:
                v(p, rel=f"assets/a.{ext}")
        for _ in range(60):                                        # random corruption
            b = bytearray(data)
            for _ in range(3):
                b[rng.randrange(len(b))] = rng.randrange(256)
            p.write_bytes(bytes(b))
            v(p, rel=f"assets/a.{ext}")
