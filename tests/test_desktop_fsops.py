"""Desktop file operations: the safe move/rename/mkdir/delete service and its undo.

Every test works in a fresh temporary project; nothing touches real data.
"""

from __future__ import annotations

import json
import os

import pytest

from jarvis.desktop.fsops import FileOpError, FileOps, check_name


@pytest.fixture
def proj(tmp_path):
    root = tmp_path / "proj"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "a.py").write_text("A = 1\n", encoding="utf-8")
    (root / "pkg" / "b.py").write_text("B = 2\n", encoding="utf-8")
    (root / "other").mkdir()
    (root / "other" / "a.py").write_text("OTHER = 1\n", encoding="utf-8")
    (root / "top.txt").write_text("top\n", encoding="utf-8")
    return root


@pytest.fixture
def ops(proj, tmp_path):
    return FileOps(proj, tmp_path / "store" / "fsops.json")


def code_of(fn) -> str:
    with pytest.raises(FileOpError) as info:
        fn()
    return info.value.code


def test_move_file_and_undo_redo(ops, proj):
    tx = ops.move(["pkg/b.py"], "other")
    assert tx.moves() == [("pkg/b.py", "other/b.py")]
    assert (proj / "other" / "b.py").read_text(encoding="utf-8") == "B = 2\n"
    assert not (proj / "pkg" / "b.py").exists()
    assert ops.state()["can_undo"] and "Move b.py to other" in ops.state()["undo_label"]
    ops.undo()
    assert (proj / "pkg" / "b.py").exists() and not (proj / "other" / "b.py").exists()
    assert ops.state()["can_redo"]
    ops.redo()
    assert (proj / "other" / "b.py").exists()


def test_move_to_project_root(ops, proj):
    ops.move(["pkg/b.py"], "")
    assert (proj / "b.py").exists()


def test_collision_never_overwrites(ops, proj):
    with pytest.raises(FileOpError) as info:
        ops.move(["pkg/a.py"], "other")
    assert info.value.code == "collision"
    assert info.value.conflicts == ["other/a.py"]
    assert (proj / "other" / "a.py").read_text(encoding="utf-8") == "OTHER = 1\n"
    assert (proj / "pkg" / "a.py").read_text(encoding="utf-8") == "A = 1\n"


def test_batch_with_one_collision_moves_nothing(ops, proj):
    assert code_of(lambda: ops.move(["pkg/b.py", "pkg/a.py"], "other")) == "collision"
    assert (proj / "pkg" / "b.py").exists() and not (proj / "other" / "b.py").exists()


def test_folder_into_itself_is_refused(ops, proj):
    (proj / "pkg" / "sub").mkdir()
    assert code_of(lambda: ops.move(["pkg"], "pkg/sub")) == "cycle"
    assert code_of(lambda: ops.move(["pkg"], "pkg")) == "cycle"


def test_noop_move(ops):
    assert code_of(lambda: ops.move(["pkg/a.py"], "pkg")) == "noop"


@pytest.mark.parametrize("bad", ["../outside.txt", "..\\outside.txt", "pkg/../../x", "C:/Windows",
                                 "/etc/passwd", "//server/share", "pkg//a.py"])
def test_paths_outside_the_project_are_rejected(ops, bad):
    assert code_of(lambda: ops.move([bad], "pkg")) == "outside"
    assert code_of(lambda: ops.move(["pkg/a.py"], bad)) == "outside"


def test_protected_folders_cannot_be_touched(ops, proj):
    (proj / ".git").mkdir()
    (proj / ".git" / "HEAD").write_text("ref\n", encoding="utf-8")
    assert code_of(lambda: ops.move([".git/HEAD"], "pkg")) == "protected"
    assert code_of(lambda: ops.delete([".git"])) == "protected"
    assert code_of(lambda: ops.move(["pkg/a.py"], ".jarvis")) == "protected"


def test_junction_leading_outside_is_rejected(ops, proj, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("s", encoding="utf-8")
    link = proj / "link"
    try:
        if os.name == "nt":
            import subprocess
            r = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)], capture_output=True)
            if r.returncode != 0:
                pytest.skip("cannot create a junction here")
        else:
            link.symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("cannot create links here")
    assert code_of(lambda: ops.move(["link/secret.txt"], "pkg")) == "outside"
    assert (outside / "secret.txt").exists()


def test_rename_and_case_only_rename(ops, proj):
    ops.rename("pkg/a.py", "alpha.py")
    assert (proj / "pkg" / "alpha.py").exists()
    ops.rename("pkg/alpha.py", "Alpha.py")
    assert "Alpha.py" in os.listdir(proj / "pkg")
    ops.undo()
    assert "alpha.py" in os.listdir(proj / "pkg")
    ops.redo()
    assert "Alpha.py" in os.listdir(proj / "pkg")
    ops.undo()
    ops.undo()
    assert sorted(os.listdir(proj / "pkg")) == ["a.py", "b.py"]


def test_rename_collision_and_bad_names(ops):
    assert code_of(lambda: ops.rename("pkg/a.py", "b.py")) == "collision"
    for bad in ["", "..", "a/b.py", "x:y", "CON", "nul.txt", "trailing. ", "q?.py"]:
        with pytest.raises(FileOpError):
            check_name(bad)


def test_mkdir_and_undo(ops, proj):
    ops.mkdir("pkg", "security")
    assert (proj / "pkg" / "security").is_dir()
    assert code_of(lambda: ops.mkdir("pkg", "security")) == "collision"
    ops.undo()
    assert not (proj / "pkg" / "security").exists()


def test_delete_goes_to_trash_and_undo_restores(ops, proj):
    tx = ops.delete(["pkg/a.py", "top.txt"])
    assert not (proj / "pkg" / "a.py").exists()
    trashed = proj / ".jarvis" / "trash" / tx.id / "pkg" / "a.py"
    assert trashed.read_text(encoding="utf-8") == "A = 1\n"
    info = ops.trash_info()
    assert info["files"] >= 2 and info["bytes"] > 0
    ops.undo()
    assert (proj / "pkg" / "a.py").read_text(encoding="utf-8") == "A = 1\n"
    assert (proj / "top.txt").exists()


def test_delete_folder_and_child_keeps_outermost(ops, proj):
    tx = ops.delete(["pkg", "pkg/a.py"])
    assert [o["src"] for o in tx.ops] == ["pkg"]
    ops.undo()
    assert (proj / "pkg" / "a.py").exists()


def test_undo_refuses_when_disk_changed(ops, proj):
    ops.move(["pkg/b.py"], "other")
    (proj / "pkg" / "b.py").write_text("new file in the old place\n", encoding="utf-8")
    assert code_of(ops.undo) == "stale"
    assert (proj / "pkg" / "b.py").read_text(encoding="utf-8") == "new file in the old place\n"
    assert (proj / "other" / "b.py").exists()


def test_nothing_to_undo(ops):
    assert code_of(ops.undo) == "empty"
    assert code_of(ops.redo) == "empty"


def test_journal_survives_restart_and_ignores_other_roots(ops, proj, tmp_path):
    ops.move(["pkg/b.py"], "other")
    again = FileOps(proj, tmp_path / "store" / "fsops.json")
    assert again.state()["can_undo"]
    again.undo()
    assert (proj / "pkg" / "b.py").exists()
    data = json.loads((tmp_path / "store" / "fsops.json").read_text(encoding="utf-8"))
    data["root"] = str(tmp_path / "elsewhere")
    (tmp_path / "store" / "fsops.json").write_text(json.dumps(data), encoding="utf-8")
    assert not FileOps(proj, tmp_path / "store" / "fsops.json").state()["can_redo"]


@pytest.mark.skipif(os.name != "nt", reason="Windows file locking")
def test_locked_file_is_reported_not_forced(ops, proj):
    import msvcrt  # noqa: F401  (Windows only)
    path = proj / "pkg" / "a.py"
    # An open handle without FILE_SHARE_DELETE blocks rename on Windows.
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = wintypes.HANDLE
    handle = k32.CreateFileW(str(path), 0x80000000, 0x1, None, 3, 0x80, None)   # GENERIC_READ, FILE_SHARE_READ
    if handle in (None, wintypes.HANDLE(-1).value):
        pytest.skip("could not open a locking handle")
    try:
        assert code_of(lambda: ops.move(["pkg/a.py"], "other/..")) == "outside"
        (proj / "dest").mkdir()
        assert code_of(lambda: ops.move(["pkg/a.py"], "dest")) == "locked"
        assert path.exists() and not (proj / "dest" / "a.py").exists()
    finally:
        k32.CloseHandle(handle)


def test_on_change_callback_sees_each_direction(proj, tmp_path):
    seen = []
    ops = FileOps(proj, tmp_path / "j.json", on_change=lambda tx, d: seen.append((tx.kind, d)))
    ops.mkdir("", "new")
    ops.undo()
    ops.redo()
    assert seen == [("mkdir", "do"), ("mkdir", "undo"), ("mkdir", "redo")]
