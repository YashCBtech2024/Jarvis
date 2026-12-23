"""Zone rules for work outside the project root.

These are the tests that matter most in the whole suite: they are the only
thing standing between a mis-typed path and the user's operating system.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from jarvis import safety
from jarvis.permissions import PermissionEngine
from jarvis.tools.files import DeletePath, WriteFile


@pytest.fixture
def roots(tmp_path):
    project = tmp_path / "project"
    docs = tmp_path / "home" / "Documents"
    project.mkdir(parents=True)
    docs.mkdir(parents=True)
    return project, docs


class FakeConfig:
    def __init__(self, allowed):
        self._allowed = allowed

    def get(self, key, default=None):
        if key == "file_access.allowed_roots":
            return self._allowed
        return default


# -- classification --------------------------------------------------------


def test_paths_in_the_project_are_the_project_zone(roots):
    project, _ = roots
    zone = safety.classify(project / "src" / "main.py", project)
    assert zone.kind == safety.PROJECT
    assert not zone.refused and not zone.needs_loud_prompt


def test_an_allowed_root_is_permitted_but_still_prompts(roots):
    project, docs = roots
    cfg = FakeConfig([str(docs)])
    zone = safety.classify(docs / "report.txt", project, cfg)
    assert zone.kind == safety.ALLOWED
    assert zone.needs_loud_prompt and not zone.refused


def test_anywhere_else_is_outside(roots, tmp_path):
    project, _ = roots
    zone = safety.classify(tmp_path / "stray" / "file.txt", project, FakeConfig([]))
    assert zone.kind == safety.OUTSIDE
    assert zone.needs_loud_prompt


@pytest.mark.skipif(os.name != "nt", reason="Windows system locations")
def test_windows_system_directories_are_protected(roots):
    project, _ = roots
    system_root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
    for target in (system_root / "System32" / "drivers" / "etc" / "hosts", system_root / "notepad.exe"):
        zone = safety.classify(target, project)
        assert zone.kind == safety.PROTECTED, target
        assert zone.refused


def test_credential_directories_are_protected(roots):
    project, _ = roots
    zone = safety.classify(Path.home() / ".ssh" / "id_rsa", project)
    assert zone.refused


def test_files_that_hold_secrets_are_protected_by_name(roots, tmp_path):
    project, _ = roots
    zone = safety.classify(tmp_path / "elsewhere" / ".env", project, FakeConfig([]))
    assert zone.refused


def test_the_home_directory_itself_is_protected(roots):
    project, _ = roots
    zone = safety.classify(Path.home(), project, FakeConfig([]))
    assert zone.refused


def test_a_protected_zone_beats_an_allowed_root(roots):
    """Listing the home directory as allowed must not unlock .ssh inside it."""
    project, _ = roots
    cfg = FakeConfig([str(Path.home())])
    assert safety.classify(Path.home() / ".ssh" / "config", project, cfg).refused


# -- the permission engine -------------------------------------------------


def _engine(project, mode="default", answer="yes", allowed=()):
    asked: list[str] = []

    def asker(tool, args, risk, note=""):
        asked.append(note)
        return answer

    engine = PermissionEngine(
        mode=mode, asker=asker, project_root=project, config=FakeConfig(list(allowed))
    )
    engine._asked = asked  # type: ignore[attr-defined]
    return engine


def test_writing_outside_the_project_asks_and_shows_the_full_path(roots):
    project, docs = roots
    engine = _engine(project, allowed=[str(docs)])
    decision = engine.check(WriteFile(), {"path": str(docs / "out.txt"), "content": "x"})
    assert decision.allowed and decision.asked
    assert str(docs) in engine._asked[0]


def test_yolo_mode_still_asks_once_the_path_leaves_the_project(roots):
    """yolo is a promise about the project, not about the machine."""
    project, docs = roots
    engine = _engine(project, mode="yolo", answer="no", allowed=[str(docs)])
    assert engine.check(WriteFile(), {"path": str(project / "in.txt"), "content": "x"}).allowed
    assert not engine.check(WriteFile(), {"path": str(docs / "out.txt"), "content": "x"}).allowed


def test_an_allow_rule_does_not_reach_outside_the_project(roots):
    project, docs = roots
    engine = _engine(project, answer="no", allowed=[str(docs)])
    engine.rules = {"write_file(*)": "allow"}
    assert engine.check(WriteFile(), {"path": str(project / "a.txt"), "content": "x"}).allowed
    assert not engine.check(WriteFile(), {"path": str(docs / "b.txt"), "content": "x"}).allowed


def test_accept_edits_does_not_reach_outside_the_project(roots):
    project, docs = roots
    engine = _engine(project, mode="acceptEdits", answer="no", allowed=[str(docs)])
    assert not engine.check(WriteFile(), {"path": str(docs / "b.txt"), "content": "x"}).allowed


def test_protected_paths_are_refused_without_ever_asking(roots):
    project, _ = roots
    engine = _engine(project, mode="yolo", answer="yes")
    decision = engine.check(WriteFile(), {"path": str(Path.home() / ".ssh" / "id_rsa"), "content": "x"})
    assert not decision.allowed
    assert not engine._asked, "a protected path must not even be offered to the user"


def test_both_ends_of_a_move_are_checked(roots):
    project, _ = roots
    engine = _engine(project, answer="no")
    decision = engine.check(
        type("Move", (), {"name": "move_path", "risk": lambda self, a: "cautious", "read_only": False})(),
        {"source": str(project / "a.txt"), "destination": str(Path.home() / ".ssh" / "a.txt")},
    )
    assert not decision.allowed


# -- deletion --------------------------------------------------------------


def test_deleting_outside_the_project_is_recoverable(ctx, tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "jarvis-home"))
    victim = tmp_path.parent / "stray-file.txt"
    victim.write_text("important", encoding="utf-8")

    result = DeletePath().run(ctx, {"path": str(victim)})

    assert result.ok, result.content
    assert not victim.exists()
    recovered = list((tmp_path / "jarvis-home" / "trash").rglob("stray-file.txt"))
    assert recovered, "the file must still exist in the trash"
    assert recovered[0].read_text(encoding="utf-8") == "important"


def test_deleting_a_protected_path_is_refused(ctx):
    result = DeletePath().run(ctx, {"path": str(Path.home() / ".ssh")})
    assert not result.ok
