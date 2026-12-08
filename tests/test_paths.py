import os

import pytest

from creaengine.errors import AbError
from creaengine.paths import check_output_rel, open_output_dir, safe_read_path

ROOTS = ("assets",)


@pytest.fixture
def ws(tmp_path):
    (tmp_path / "ws" / "assets" / "images").mkdir(parents=True)
    (tmp_path / "ws" / "brand-kit").mkdir()
    (tmp_path / "outside").mkdir()
    return tmp_path / "ws"


@pytest.mark.parametrize("bad", ["/etc/passwd", "../x.png", "assets/../../x.png", "assets/./x.png",
                                 "", "assets\x00/x.png", "~/x.png", "other/x.png", "assets",
                                 ".agentbridge/staging/x.png", "assets//x.png"])
def test_rejects_unsafe_output_paths(ws, bad):
    with pytest.raises(AbError) as e:
        check_output_rel(ws, ROOTS, bad)
    assert e.value.code == "E_PATH_ESCAPE"


def test_accepts_plain_output_path(ws):
    assert check_output_rel(ws, ROOTS, "assets/images/new/a.png").name == "a.png"


def test_symlinked_directory_inside_workspace_is_rejected_for_writes(ws):
    """brand-kit is inside the workspace, but writing through a link would hit shared assets."""
    os.symlink(ws / "brand-kit", ws / "assets" / "images" / "linked")
    with pytest.raises(AbError) as e:
        check_output_rel(ws, ROOTS, "assets/images/linked/a.png")
    assert e.value.code == "E_PATH_ESCAPE"
    with pytest.raises(AbError):
        open_output_dir(ws, ROOTS, "assets/images/linked/a.png", create=True)
    assert list((ws / "brand-kit").iterdir()) == []


def test_symlink_escaping_workspace_is_rejected(ws, tmp_path):
    os.symlink(tmp_path / "outside", ws / "assets" / "esc")
    for fn in (lambda: check_output_rel(ws, ROOTS, "assets/esc/a.png"),
               lambda: open_output_dir(ws, ROOTS, "assets/esc/a.png", create=True)):
        with pytest.raises(AbError) as e:
            fn()
        assert e.value.code == "E_PATH_ESCAPE"
    assert list((tmp_path / "outside").iterdir()) == []


def test_symlinked_output_root_is_rejected(ws, tmp_path):
    os.rmdir(ws / "assets" / "images"); os.rmdir(ws / "assets")
    os.symlink(tmp_path / "outside", ws / "assets")
    with pytest.raises(AbError):
        check_output_rel(ws, ROOTS, "assets/a.png")
    with pytest.raises(AbError):
        open_output_dir(ws, ROOTS, "assets/a.png", create=True)


def test_symlinked_final_file_is_rejected(ws, tmp_path):
    (tmp_path / "outside" / "t.png").write_bytes(b"x")
    os.symlink(tmp_path / "outside" / "t.png", ws / "assets" / "a.png")
    with pytest.raises(AbError):
        check_output_rel(ws, ROOTS, "assets/a.png")


def test_swap_to_symlink_after_check_is_caught_by_nofollow_open(ws, tmp_path):
    check_output_rel(ws, ROOTS, "assets/images/n/a.png")        # passes: nothing there yet
    os.symlink(tmp_path / "outside", ws / "assets" / "images" / "n")   # attacker swap
    with pytest.raises(AbError) as e:
        open_output_dir(ws, ROOTS, "assets/images/n/a.png", create=True)
    assert e.value.code == "E_PATH_ESCAPE"


def test_open_output_dir_creates_only_inside_root(ws):
    fd, name = open_output_dir(ws, ROOTS, "assets/images/deep/er/a.png", create=True)
    os.close(fd)
    assert name == "a.png" and (ws / "assets/images/deep/er").is_dir()


def test_safe_read_path_allows_inside_symlink_rejects_escaping(ws, tmp_path):
    (ws / "brand-kit" / "p.png").write_bytes(b"x")
    os.symlink(ws / "brand-kit", ws / "assets" / "images" / "in")
    assert safe_read_path(ws, "assets/images/in/p.png").read_bytes() == b"x"
    os.symlink(tmp_path / "outside", ws / "assets" / "images" / "out")
    with pytest.raises(AbError):
        safe_read_path(ws, "assets/images/out")
