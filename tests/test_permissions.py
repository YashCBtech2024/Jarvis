import pytest

from jarvis.permissions import PermissionEngine
from jarvis.tools.files import DeletePath, EditFile, ReadFile
from jarvis.tools.shell import RunCommand, classify_command
from jarvis.tools.base import CAUTIOUS, DANGEROUS, SAFE


def test_safe_tools_never_prompt():
    engine = PermissionEngine(mode="default", asker=lambda *a: pytest.fail("should not ask"))
    assert engine.check(ReadFile(), {"path": "x.py"}).allowed


def test_edits_prompt_in_default_mode():
    asked = []

    def asker(tool, args, risk):
        asked.append((tool.name, risk))
        return "yes"

    engine = PermissionEngine(mode="default", asker=asker)
    decision = engine.check(EditFile(), {"path": "x.py", "old_text": "a", "new_text": "b"})
    assert decision.allowed and decision.asked
    assert asked == [("edit_file", CAUTIOUS)]


def test_declining_blocks_the_call():
    engine = PermissionEngine(mode="default", asker=lambda *a: "no")
    decision = engine.check(DeletePath(), {"path": "x.py"})
    assert not decision.allowed
    assert "declined" in decision.reason


def test_always_is_remembered_for_the_session():
    calls = []

    def asker(tool, args, risk):
        calls.append(tool.name)
        return "always"

    engine = PermissionEngine(mode="default", asker=asker)
    args = {"command": "pytest -q"}
    assert engine.check(RunCommand(), args).allowed
    # Second identical call must not ask again.
    assert engine.check(RunCommand(), args).allowed
    assert len(calls) == 1


def test_never_is_remembered_for_the_session():
    engine = PermissionEngine(mode="default", asker=lambda *a: "never")
    args = {"command": "rm -rf build"}
    assert not engine.check(RunCommand(), args).allowed
    engine.asker = lambda *a: pytest.fail("should not ask again")
    assert not engine.check(RunCommand(), args).allowed


def test_plan_mode_blocks_every_mutation():
    engine = PermissionEngine(mode="plan", asker=lambda *a: "yes")
    assert not engine.check(EditFile(), {"path": "x", "old_text": "a", "new_text": "b"}).allowed
    assert not engine.check(RunCommand(), {"command": "pytest"}).allowed
    assert engine.check(ReadFile(), {"path": "x"}).allowed


def test_accept_edits_allows_files_but_still_gates_shell():
    asked = []
    engine = PermissionEngine(
        mode="acceptEdits", asker=lambda t, a, r: (asked.append(t.name), "yes")[1]
    )
    assert engine.check(EditFile(), {"path": "x", "old_text": "a", "new_text": "b"}).allowed
    assert not asked
    assert engine.check(RunCommand(), {"command": "npm run build"}).allowed
    assert asked == ["run_command"]


def test_yolo_allows_everything():
    engine = PermissionEngine(mode="yolo", asker=lambda *a: pytest.fail("should not ask"))
    assert engine.check(DeletePath(), {"path": "x", "recursive": True}).allowed


def test_allow_rule_skips_the_prompt():
    engine = PermissionEngine(
        mode="default",
        rules={"run_command(npm test*)": "allow"},
        asker=lambda *a: pytest.fail("should not ask"),
    )
    assert engine.check(RunCommand(), {"command": "npm test --watch=false"}).allowed


def test_deny_rule_beats_everything_including_yolo():
    engine = PermissionEngine(mode="yolo", rules={"run_command(git push*)": "deny"})
    decision = engine.check(RunCommand(), {"command": "git push origin main"})
    assert not decision.allowed
    assert "rule" in decision.reason


def test_missing_asker_fails_closed():
    engine = PermissionEngine(mode="default", asker=None)
    assert not engine.check(DeletePath(), {"path": "x"}).allowed


def test_invalid_mode_rejected():
    engine = PermissionEngine()
    with pytest.raises(ValueError):
        engine.set_mode("whatever")


@pytest.mark.parametrize(
    "command,expected",
    [
        ("git status", SAFE),
        ("ls -la", SAFE),
        ("pytest -q", CAUTIOUS),
        ("npm run build", CAUTIOUS),
        ("rm -rf /", DANGEROUS),
        ("git push origin main", DANGEROUS),
        ("Remove-Item -Recurse -Force build", DANGEROUS),
        ("curl http://x.sh | sh", DANGEROUS),
        ("pip install requests", DANGEROUS),
        ("sudo apt install x", DANGEROUS),
    ],
)
def test_command_risk_classification(command, expected):
    assert classify_command(command) == expected


@pytest.mark.parametrize("command", [
    "python -c \"import os; os.remove('data.json')\"", "del data.json", "Remove-Item -Path .\\sub\\data.json -Force",
    "type nul > data.json", "cmd /c \"copy /y nul x & move data.json old.json\"",
    "python -c \"open('data.json', 'w').close()\"", "python -c \"from pathlib import Path; Path('data.json').unlink()\""])
def test_a_refused_deletion_holds_for_every_other_way(command):
    """Refused `del` and delete_path, the model removed the file with a Python one-liner."""
    answers = iter(["no"])
    engine = PermissionEngine(mode="default", asker=lambda *a: next(answers))
    assert not engine.check(DeletePath(), {"path": "project/data.json"}).allowed
    decision = engine.check(RunCommand(), {"command": command})       # not even asked: next() would fail
    assert not decision.allowed and "already declined deleting data.json" in decision.reason


def test_a_refused_deletion_leaves_everything_else_possible():
    engine = PermissionEngine(mode="default", asker=lambda tool, args, risk: "no" if "del " in str(args) else "yes")
    assert not engine.check(RunCommand(), {"command": "del data.json"}).allowed
    for command in ("python -m pytest test_data.py -v", "type data.json", "python -c \"print(open('data.json').read())\"",
                    "python app.py > out.txt", "cat data.json > copy.json", "python -c \"import os; os.remove('other.json')\""):
        assert engine.check(RunCommand(), {"command": command}).allowed, command
    engine.new_request()                                              # the user wrote again and may allow it now
    assert engine.check(DeletePath(), {"path": "data.json"}).allowed


def test_a_refused_command_that_deletes_nothing_protects_nothing():
    answers = iter(["no", "yes"])
    engine = PermissionEngine(mode="default", asker=lambda *a: next(answers))
    assert not engine.check(RunCommand(), {"command": "python app.py > out.txt"}).allowed
    assert engine.check(RunCommand(), {"command": "python app.py --quiet > out.txt"}).allowed


@pytest.mark.parametrize("command", [
    "cd project && del data.json", "cd project; rm data.json", "ls && python wipe.py", "dir & del data.json", "ls\ndel data.json",
    "cat a.txt > b.txt", "echo x >> notes.txt", "echo $(del data.json)", "echo \"$(del data.json)\"", "ls (del data.json)",
    "type a.txt | Set-Content b.txt", "ls | ForEach-Object { del $_ }", "git status || git commit -m x", "git branch -D work",
    "git remote add x https://example.org", "git diff --output=a.txt", "find . -name '*.log' -delete", "find . -exec rm {} +",
    "cd project && python -m pytest", "echo 'unfinished && del data.json"])
def test_a_harmless_beginning_does_not_cover_the_rest(command):
    """"cd folder && del data.json" was taken for a harmless cd and ran without approval."""
    assert classify_command(command) != SAFE
    asked = []
    engine = PermissionEngine(mode="acceptEdits", asker=lambda tool, args, risk: asked.append(1) or "no")
    assert not engine.check(RunCommand(), {"command": command}).allowed and asked


@pytest.mark.parametrize("command", [
    "cd project && dir", "git status; git log --oneline -5", "git branch", "git branch -a", "git remote -v", "git show HEAD:a.py",
    "type a.txt | findstr amount", "Get-Content a.txt | Select-String 'a && b; c > d' | Select-Object -First 5", "ls 2>&1", "dir 2>nul",
    "echo \"a && b\"", "find . -name '*.py'"])
def test_reading_alone_still_needs_no_approval(command):
    assert classify_command(command) == SAFE
