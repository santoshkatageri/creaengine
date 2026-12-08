import struct
import zlib

from creaengine.adapters.fake import make_png
from creaengine.validate import inspect_file, parse_size, validate_artifact


def v(path, rel="assets/a.png", size=None, alpha=False, max_bytes=10**7):
    return validate_artifact(path, output_rel=rel, size=size, alpha=alpha, max_bytes=max_bytes)


def test_png_ok_and_facts(tmp_path):
    p = tmp_path / "a.png"; p.write_bytes(make_png(1280, 720))
    r = v(p, size=(1280, 720))
    assert r.ok and r.facts["width"] == 1280 and r.facts["height"] == 720
    assert r.facts["has_alpha"] is False and r.facts["mime"] == "image/png"


def test_dimension_mismatch_reports_measured_facts(tmp_path):
    """SPIKE-CODEX-001 produced 1254x1254; a 1280x720 brief must fail with those numbers."""
    p = tmp_path / "a.png"; p.write_bytes(make_png(1254, 1254))
    r = v(p, size=(1280, 720))
    assert not r.ok
    assert r.failures == [{"check": "dimensions", "expected": "1280x720", "actual": "1254x1254"}]


def test_alpha_required_but_rgb_fails(tmp_path):
    p = tmp_path / "a.png"; p.write_bytes(make_png(8, 8))
    assert [f["check"] for f in v(p, alpha=True).failures] == ["alpha_channel"]
    p.write_bytes(make_png(8, 8, alpha=True, a=0))          # real transparency
    assert v(p, alpha=True).ok


def test_trns_chunk_counts_as_transparency(tmp_path):
    raw = make_png(4, 4)
    i = raw.index(b"IDAT") - 4
    trns = struct.pack(">I", 6) + b"tRNS" + b"\0" * 6
    trns += struct.pack(">I", zlib.crc32(b"tRNS" + b"\0" * 6) & 0xFFFFFFFF)
    p = tmp_path / "a.png"; p.write_bytes(raw[:i] + trns + raw[i:])
    r = v(p)
    assert r.ok and r.facts["has_alpha"] is True and r.facts["transparent_pixels"] is False   # key matches no pixel


def test_wrong_extension_empty_and_oversize(tmp_path):
    p = tmp_path / "a.jpg"; p.write_bytes(make_png(8, 8))
    assert "magic_matches_extension" in [f["check"] for f in v(p, rel="assets/a.jpg").failures]
    e = tmp_path / "e.png"; e.write_bytes(b"")
    assert "non_empty" in [f["check"] for f in v(e).failures]
    big = tmp_path / "b.png"; big.write_bytes(make_png(64, 64))
    assert "max_bytes" in [f["check"] for f in v(big, max_bytes=10).failures]


def test_text_file_named_png_is_rejected(tmp_path):
    p = tmp_path / "a.png"; p.write_text("not an image")
    assert not v(p).ok


def test_jpeg_and_webp_are_decoded_for_dimensions(tmp_path):
    from PIL import Image
    for fmt, ext in (("JPEG", "jpg"), ("WEBP", "webp")):
        p = tmp_path / f"a.{ext}"; Image.new("RGB", (1280, 720), (10, 20, 30)).save(p, fmt)
        r = v(p, rel=f"assets/a.{ext}", size=(1280, 720))
        assert r.ok and (r.facts["format"], r.facts["width"], r.facts["height"]) == (ext.replace("jpg", "jpeg"), 1280, 720)
    w = tmp_path / "t.webp"; Image.new("RGBA", (8, 8), (0, 0, 0, 0)).save(w, "WEBP", lossless=True)
    assert v(w, rel="assets/t.webp", alpha=True).ok


def test_inspect_file_is_magic_only_and_never_raises(tmp_path):
    p = tmp_path / "a.png"; p.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\x04IHDRab")
    assert inspect_file(p)["format"] == "png"


def test_pdf_and_svg_get_magic_checks_only(tmp_path):
    pdf = tmp_path / "a.pdf"; pdf.write_bytes(b"%PDF-1.7\n...")
    assert v(pdf, rel="assets/a.pdf", size=(1, 1)).ok          # no raster dimensions to compare
    svg = tmp_path / "a.svg"; svg.write_text('<?xml version="1.0"?><svg xmlns="http://www.w3.org/2000/svg"/>')
    assert v(svg, rel="assets/a.svg").ok


def test_parse_size():
    assert parse_size("1280x720") == (1280, 720)
    assert parse_size("16 pages, A4 portrait, RGB, screen PDF") is None
    assert parse_size(None) is None
