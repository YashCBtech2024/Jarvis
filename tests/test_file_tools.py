from jarvis.tools.files import (
    DeletePath,
    EditFile,
    GlobFiles,
    ListDir,
    MovePath,
    MultiEdit,
    ReadFile,
    WriteFile,
)


def test_read_file_numbers_lines(ctx):
    result = ReadFile().run(ctx, {"path": "src/app.py"})
    assert result.ok
    assert "def greet(name):" in result.content
    assert "    1|" in result.content


def test_read_file_missing(ctx):
    result = ReadFile().run(ctx, {"path": "nope.py"})
    assert not result.ok
    assert "does not exist" in result.content


def test_read_file_offset_and_limit(ctx):
    result = ReadFile().run(ctx, {"path": "src/app.py", "offset": 5, "limit": 1})
    assert result.ok
    assert "farewell" in result.content
    assert "def greet" not in result.content


def test_write_creates_file_and_parents(ctx, project):
    result = WriteFile().run(ctx, {"path": "a/b/new.txt", "content": "hello\n"})
    assert result.ok
    assert (project / "a" / "b" / "new.txt").read_text(encoding="utf-8") == "hello\n"


def test_write_existing_produces_diff(ctx):
    result = WriteFile().run(ctx, {"path": "README.md", "content": "# Changed\n"})
    assert result.ok
    assert "-# Demo" in result.detail
    assert "+# Changed" in result.detail


def test_edit_replaces_exact_text(ctx, project):
    result = EditFile().run(
        ctx,
        {"path": "src/app.py", "old_text": "return 'bye'", "new_text": "return f'bye {name}'"},
    )
    assert result.ok
    assert "f'bye {name}'" in (project / "src" / "app.py").read_text(encoding="utf-8")


def test_edit_rejects_missing_text(ctx):
    result = EditFile().run(
        ctx, {"path": "src/app.py", "old_text": "not_present_anywhere", "new_text": "x"}
    )
    assert not result.ok
    assert "not found" in result.content


def test_edit_rejects_ambiguous_text(ctx, project):
    (project / "dup.py").write_text("x = 1\nx = 1\n", encoding="utf-8")
    result = EditFile().run(ctx, {"path": "dup.py", "old_text": "x = 1", "new_text": "x = 2"})
    assert not result.ok
    assert "appears 2 times" in result.content


def test_edit_replace_all(ctx, project):
    (project / "dup.py").write_text("x = 1\nx = 1\n", encoding="utf-8")
    result = EditFile().run(
        ctx, {"path": "dup.py", "old_text": "x = 1", "new_text": "x = 2", "replace_all": True}
    )
    assert result.ok
    assert (project / "dup.py").read_text(encoding="utf-8") == "x = 2\nx = 2\n"


def test_edit_reports_whitespace_mismatch(ctx, project):
    # The file is tab-indented; the model guesses spaces. The raw text is absent
    # but the stripped text is present, so the hint must fire.
    (project / "ws.py").write_text("\tindented = True\n", encoding="utf-8")
    result = EditFile().run(
        ctx, {"path": "ws.py", "old_text": "    indented = True", "new_text": "    indented = False"}
    )
    assert not result.ok
    assert "whitespace" in result.content


def test_multi_edit_is_atomic(ctx, project):
    original = (project / "src" / "app.py").read_text(encoding="utf-8")
    result = MultiEdit().run(
        ctx,
        {
            "path": "src/app.py",
            "edits": [
                {"old_text": "def greet", "new_text": "def hello"},
                {"old_text": "THIS_DOES_NOT_EXIST", "new_text": "x"},
            ],
        },
    )
    assert not result.ok
    # Nothing must have been written, including the first, valid edit.
    assert (project / "src" / "app.py").read_text(encoding="utf-8") == original


def test_multi_edit_applies_all(ctx, project):
    result = MultiEdit().run(
        ctx,
        {
            "path": "src/app.py",
            "edits": [
                {"old_text": "def greet", "new_text": "def hello"},
                {"old_text": "def farewell", "new_text": "def goodbye"},
            ],
        },
    )
    assert result.ok
    text = (project / "src" / "app.py").read_text(encoding="utf-8")
    assert "def hello" in text and "def goodbye" in text


def test_list_dir_skips_vendor_directories(ctx):
    result = ListDir().run(ctx, {"path": ".", "depth": 2})
    assert result.ok
    assert "node_modules" not in result.content
    assert "app.py" in result.content


def test_glob_finds_by_pattern(ctx):
    result = GlobFiles().run(ctx, {"pattern": "**/*.py"})
    assert result.ok
    assert "src/app.py" in result.content
    assert "node_modules" not in result.content


def test_glob_no_match(ctx):
    result = GlobFiles().run(ctx, {"pattern": "*.rs"})
    assert result.ok
    assert "No files matched" in result.content


def test_delete_outside_project_is_recoverable(ctx, tmp_path, monkeypatch):
    """Outside the project nothing is erased - see tests/test_safety.py."""
    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "jarvis-home"))
    outside = tmp_path.parent / "outside.txt"
    outside.write_text("x", encoding="utf-8")
    result = DeletePath().run(ctx, {"path": str(outside)})
    assert result.ok
    assert not outside.exists()
    assert list((tmp_path / "jarvis-home" / "trash").rglob("outside.txt"))
    assert "trash" in result.content


def test_delete_directory_needs_recursive(ctx, project):
    (project / "junkdir").mkdir()
    result = DeletePath().run(ctx, {"path": "junkdir"})
    assert not result.ok
    assert (project / "junkdir").exists()


def test_delete_file_works(ctx, project):
    target = project / "gone.txt"
    target.write_text("x", encoding="utf-8")
    result = DeletePath().run(ctx, {"path": "gone.txt"})
    assert result.ok
    assert not target.exists()


def test_move_renames(ctx, project):
    result = MovePath().run(ctx, {"source": "README.md", "destination": "docs/README.md"})
    assert result.ok
    assert (project / "docs" / "README.md").exists()
    assert not (project / "README.md").exists()


def test_move_refuses_to_clobber(ctx, project):
    (project / "other.md").write_text("x", encoding="utf-8")
    result = MovePath().run(ctx, {"source": "README.md", "destination": "other.md"})
    assert not result.ok
    assert "already exists" in result.content


def test_backup_written_for_edits(ctx, project):
    EditFile().run(ctx, {"path": "README.md", "old_text": "# Demo", "new_text": "# New"})
    backups = list((project / ".jarvis" / "backups").iterdir())
    assert backups, "an edit should leave a restorable backup"
    assert "# Demo" in backups[0].read_text(encoding="utf-8")


# -- a file can be huge in very few lines ---------------------------------

def test_a_wide_file_is_outlined_not_read_whole(tmp_path, ctx):
    """Reproduces a real context blow-out.

    A CAD preview - 23 KB of base64 image across 38 lines - sailed past the
    line-count gate and went into the context whole, costing about 6,000
    tokens and killing the turn.
    """
    big = tmp_path / "preview.html"
    big.write_text("<html>\n" + "\n".join("x" * 2000 for _ in range(20)), encoding="utf-8")
    result = ReadFile().run(ctx, {"path": str(big)})
    assert result.ok
    assert len(result.content) < 8000, "a 40 KB file came back whole"


def test_a_small_file_is_still_read_whole(tmp_path, ctx):
    small = tmp_path / "small.py"
    small.write_text("def f():\n    return 1\n", encoding="utf-8")
    result = ReadFile().run(ctx, {"path": str(small)})
    assert "return 1" in result.content


def test_list_dir_shows_when_files_changed(ctx):
    """Without dates "the latest report" was a guess, and a wrong one."""
    import os
    import time
    from jarvis.tools.files import ListDir
    f = ctx.project_root / "report.txt"
    f.write_text("x", encoding="utf-8")
    os.utime(f, (1_700_000_000, 1_700_000_000))
    want = time.strftime("%Y-%m-%d %H:%M", time.localtime(1_700_000_000))
    assert f"report.txt  (1b, {want})" in ListDir().run(ctx, {}).content
