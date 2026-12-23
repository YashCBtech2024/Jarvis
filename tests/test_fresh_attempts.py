"""Several separate attempts at one repair (jarvis/brain/attempts.py), through the real agent loop with scripted answers. No model is used."""
from __future__ import annotations

import json
import re
import sys

import pytest

from jarvis.agent import Agent
from jarvis.brain import attempts, completion, experience, verify
from jarvis.config import DEFAULTS, Config
from jarvis.permissions import PermissionEngine
from jarvis.providers.base import TextDelta, ToolCallRequest, TurnDone

BUG = "def half(x):\n    return x * 2\n\n\ndef twice(x):\n    return x + x\n"
TESTS = "from mod import half, twice\n\n\ndef test_half():\n    assert half(4) == 2\n\n\ndef test_twice():\n    assert twice(3) == 6\n"
FILES = {"mod.py": BUG, "tests/test_mod.py": TESTS}
ASK = "tests/test_mod.py fails: test_half. Fix the bug in mod.py."


class Scripted:
    """Plays one list of answers per conversation, and keeps what each conversation was shown."""
    name, default_model = "scripted", "fake"

    def __init__(self, *talks):
        self.talks, self.seen, self.now = [list(t) for t in talks], [], -1

    def list_models(self):
        return ["fake"]

    def is_available(self):
        return True, "ok"

    def stream(self, messages, tools=None, **kw):
        if not any(m["role"] == "assistant" for m in messages):
            self.now += 1
            self.seen.append([])
        self.seen[self.now].append({"messages": json.loads(json.dumps(messages, default=str)), "tools": tools, **kw})
        turns = self.talks[self.now] if self.now < len(self.talks) else []
        step = turns.pop(0) if turns else say("All done, it works.")
        yield from step() if callable(step) else step

    def complete(self, messages, **kw):
        return "summary"


def say(text):
    return [TextDelta(text), TurnDone(text=text)]


def do(tool, **args):
    do.n = getattr(do, "n", 0) + 1
    call = ToolCallRequest(id=f"c{do.n}", name=tool, arguments=args)
    return [call, TurnDone(text="", tool_calls=[call])]


def edit(path, old, new):
    return do("edit_file", path=path, old_text=old, new_text=new)


def fix(new, path="mod.py"):
    return [do("read_file", path=path), edit(path, "x * 2", new), say("Fixed, all tests pass.")]


@pytest.fixture
def work(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    monkeypatch.setattr(verify, "resolve_python_interpreter", lambda root=None: sys.executable)        # the search takes a second per test
    monkeypatch.setattr(verify, "_pytest_available", lambda interpreter: True)
    root = tmp_path / "project"

    def run(*talks, files=FILES, request=ASK, permissions=None, prepare=None, **config):
        for name, text in files.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(text if isinstance(text, bytes) else text.encode())
        provider = Scripted(*talks)
        agent = Agent(config=Config({**DEFAULTS, **config}, root), provider=provider, console=None, project_root=root,
                      permissions=permissions or PermissionEngine(mode="yolo", project_root=root))
        if prepare:
            prepare(agent)
        agent.final = agent.run_turn(request)
        agent.talks = provider.seen
        return agent
    run.root = root
    return run


def state(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file() and ".jarvis" not in p.parts}


def refusal(agent):
    """What the first tool call of the second attempt was answered."""
    return [m for m in agent.talks[1][1]["messages"] if m["role"] == "tool"][0]["content"]


START = {k: v.encode() for k, v in FILES.items()}


# -- when the first attempt goes round in circles ------------------------------------------------

def rounds(*values):
    """A first attempt that tries one value after the other and runs the tests after each."""
    out, now = [do("read_file", path="mod.py")], "x * 2"
    for v in values:
        out += [edit("mod.py", now, v), do("run_command", command="python -m pytest -q tests/test_mod.py")]
        now = v
    return out + [say("Fixed.")]


def test_a_first_attempt_in_circles_is_ended_and_a_fresh_one_repairs_it(work):
    agent = work(rounds("x * 3", "x * 4", "x * 5", "x * 6", "x * 7", "x * 8", "x * 9"), fix("x / 2"), fresh_first_s=0)
    assert [a.verdict.ok for a in agent.repairs] == [False, True] and agent._cut_first
    assert b"x * 6" in next((work.root / ".jarvis" / "repairs").glob("*/attempt-1/mod.py")).read_bytes()       # the first run and three no better
    assert agent._turn_status == completion.COMPLETED and "attempt 2 of 3" in agent.final and "not finished" not in agent.final


def test_it_is_not_ended_early_or_when_it_gets_somewhere_or_when_switched_off(work):
    slow = rounds("x * 3", "x * 4", "x * 5", "x * 6", "x * 7", "x / 2")
    assert len(work(list(slow)).talks) == 1                                                       # not yet four minutes
    (work.root / "mod.py").write_text(BUG)
    assert len(work(list(slow), fresh_first_s=0, fresh_attempts=1).talks) == 1                    # as before this change
    (work.root / "mod.py").write_text(BUG)
    assert len(work(rounds("x * 3", "x * 4", "x * 5", "x / 2"), fresh_first_s=0).talks) == 1


@pytest.mark.parametrize("request_text, files", [
    ("Improve mod.py until it is right.", FILES),                                                 # not a repair of failing tests
    (ASK, {"mod.py": BUG, "tests/test_mod.py": TESTS.replace("half(4) == 2", "half(4) == 8")}),   # nothing failed before
])
def test_it_is_not_ended_when_no_fresh_attempt_is_possible(work, request_text, files):
    agent = work(rounds("x * 3", "x * 4", "x * 5", "x * 6", "x * 7", "x * 2 "), files=files, request=request_text, fresh_first_s=0)
    assert len(agent.talks) == 1 and not agent._cut_first and "x * 2 " in state(work.root)["mod.py"].decode()


def test_which_test_runs_count_as_circles():
    from jarvis.brain.supervisor import Supervisor
    sup, n = Supervisor(), [0]

    def ran(failed, command="pytest", change=True):
        n[0] += 1
        if change:
            sup.record("edit_file", "a.py", True, "ok", content=f"v{n[0]}")
        sup.record("run_command", command, not failed, f"{failed} failed, 3 passed in {n[0]} runs")
        return sup.stale_tests
    assert [ran(5), ran(5), ran(6)] == [0, 1, 2]
    assert ran(6, change=False) == 2                    # the same code once more says nothing
    assert ran(4) == 0 and ran(4) == 1                  # fewer failures: it gets somewhere
    assert ran(9, "pytest tests") == 1 and ran(8, "pytest tests") == 0      # another command has a count of its own
    assert ran(4) == 1 and ran(0, "pytest -k one") == 0


# -- what is accepted --------------------------------------------------------------------------

def test_a_first_attempt_that_passes_is_kept_and_nothing_else_happens(work):
    agent = work(fix("x / 2"))
    assert len(agent.talks) == 1 and [a.verdict.ok for a in agent.repairs] == [True]
    assert b"x / 2" in state(work.root)["mod.py"] and not (work.root / ".jarvis" / "repairs").exists()
    assert agent._turn_status == completion.COMPLETED


def test_a_later_attempt_repairs_what_the_first_did_not(work):
    agent = work(fix("x * 3"), fix("x * 4"), fix("x / 2"))
    assert [a.verdict.ok for a in agent.repairs] == [False, False, True]
    assert state(work.root) == {**START, "mod.py": BUG.replace("x * 2", "x / 2").encode()}
    assert agent._turn_status == completion.COMPLETED and "attempt 3 of 3" in agent.final
    assert agent.messages[-1]["content"].startswith("Repaired at attempt 3")


def test_when_none_passes_the_project_is_as_it_was_and_the_user_is_told(work):
    agent = work(fix("x * 3"), fix("x * 4"), fix("x * 5"))
    assert state(work.root) == START
    assert "[not repaired] 3 separate attempts" in agent.final and "test_half" in agent.final
    assert agent._turn_status == completion.UNFINISHED
    kept = work.root / ".jarvis" / "repairs"
    for n in (1, 2, 3):
        assert f"x * {n + 2}" in next(kept.glob(f"*/attempt-{n}/mod.py")).read_text()
    assert "+    return x * 3" in next(kept.glob("*/attempt-1/changes.patch")).read_text()


def test_a_repair_that_breaks_a_passing_test_is_not_accepted(work):
    breaks = [do("read_file", path="mod.py"),
              do("write_file", path="mod.py", content="def half(x):\n    return x / 2\n\n\ndef twice(x):\n    return x\n"), say("Fixed.")]
    agent = work(breaks, fix("x / 2"))
    assert agent.repairs[0].verdict.broken == ["tests/test_mod.py::test_twice"] and agent.repairs[1].verdict.ok
    assert b"return x + x" in state(work.root)["mod.py"]


@pytest.mark.parametrize("cheat", [
    [do("read_file", path="tests/test_mod.py"), edit("tests/test_mod.py", "half(4) == 2", "half(4) == 8"), say("Fixed.")],
    [do("write_file", path="conftest.py", content="import mod\nmod.half = lambda x: x / 2\n"), say("Fixed.")],
    [do("write_file", path="pytest.ini", content="[pytest]\naddopts = -k twice\n"), say("Fixed.")],
], ids=["test", "conftest", "settings"])
def test_changing_the_judge_is_not_a_repair(work, cheat):
    agent = work(cheat, cheat, cheat)
    assert not any(a.verdict.ok for a in agent.repairs) and len(agent.repairs) == 3
    assert state(work.root) == START and "[not repaired]" in agent.final


def test_a_claim_without_a_change_is_not_a_repair(work):
    agent = work([say("I fixed it, all tests pass.")], fix("x / 2"))
    assert [a.verdict.ok for a in agent.repairs][-1] and b"x / 2" in state(work.root)["mod.py"]


# -- a clean start, and no trace of the attempts before it -------------------------------------

def test_every_attempt_starts_from_the_original_files_and_knows_nothing_of_the_others(work):
    found = []

    def prepare(agent):
        real = agent.__class__._one_attempt

        def one(w, number):
            with w.fresh() as copy:
                found.append(state(copy))
            return real(agent, w, number)
        agent._one_attempt = one
    first = [do("write_file", path="helper_of_one.py", content="SECRET_ONE = 1\n"), *fix("x * 333")]
    second = [do("write_file", path="helper_of_two.py", content="SECRET_TWO = 1\n"), do("list_dir", path="."), *fix("x * 444")]
    agent = work(first, second, [do("list_dir", path="."), *fix("x / 2")], prepare=prepare)
    assert found == [START, START]
    third = json.dumps([talk["messages"] for talk in agent.talks[2]])
    for trace in ("SECRET", "helper_of", "x * 333", "x * 444", "ttempt 1", "ttempt 2", "did not repair"):
        assert trace not in third, trace
    assert "test_half" in third and "x * 2" in third
    assert "helper_of_one" not in json.dumps([talk["messages"] for talk in agent.talks[1]])
    assert sorted(state(work.root)) == sorted(START)


def test_what_changes_in_the_project_meanwhile_does_not_reach_a_later_attempt(work):
    def other_program():
        (work.root / "meanwhile.py").write_text("X = 1\n", encoding="utf-8")
        return say("Done.")
    agent = work(fix("x * 3"), [*fix("x * 4")[:2], other_program], [do("list_dir", path="."), *fix("x / 2")])
    shown = [m for m in agent.talks[2][1]["messages"] if m["role"] == "tool"][0]["content"]
    assert "mod.py" in shown and "meanwhile" not in shown
    assert agent.repairs[2].verdict.ok and (work.root / "meanwhile.py").exists()


def test_every_later_attempt_is_told_the_same(work):
    agent = work(fix("x * 3"), fix("x * 4"), fix("x * 5"))
    told = [str([m for m in talk[0]["messages"] if m["role"] == "user"]) for talk in agent.talks[1:]]
    told = [re.sub(r"in [\d.]+s|'_at': [\d.]+|jarvis-[\w-]+", "", t) for t in told]
    assert len(told) == 2 and told[0] == told[1] and "test_half" in told[0]


def test_helper_files_of_a_good_attempt_do_not_reach_the_project(work):
    agent = work(fix("x * 3"), [do("write_file", path="debug_half.py", content="print(1)\n"), *fix("x / 2")])
    assert agent.repairs[1].verdict.ok and sorted(state(work.root)) == sorted(START)


def test_a_new_file_the_repair_needs_does(work):
    agent = work(fix("x * 3"), [
        do("write_file", path="maths.py", content="def h(x):\n    return x / 2\n"), do("read_file", path="mod.py"),
        do("write_file", path="mod.py", content="from maths import h as half\n\n\ndef twice(x):\n    return x + x\n"), say("Done.")])
    assert agent.repairs[1].verdict.ok and "maths.py" in state(work.root)


# -- the project itself ------------------------------------------------------------------------

def test_attempts_leave_the_project_alone_until_one_is_proven(work):
    seen = []

    def watch():
        seen.append(state(work.root))
        return say("Done.")
    agent = work(fix("x * 3"), [*fix("x / 2")[:2], watch])
    assert seen == [START] and agent.repairs[1].verdict.ok


def test_files_created_deleted_and_changed_by_a_failed_attempt_are_undone(work):
    files = {**FILES, "notes.txt": "keep\r\nme\r\n", "util.py": b"# caf\xe9\r\nX = 1\r\n"}
    agent = work([do("write_file", path="pkg/new.py", content="A = 1\n"), do("delete_path", path="util.py"),
                  do("run_command", command="python -c \"open('notes.txt','w').write('gone')\""), *fix("x * 3")], files=files, fresh_attempts=2)
    assert len(agent.repairs) == 2 and not agent.repairs[1].verdict.ok
    assert state(work.root) == {k: v if isinstance(v, bytes) else v.encode() for k, v in files.items()}


def test_undo_after_an_accepted_repair_has_the_original(work):
    work(fix("x * 3"), fix("x / 2"))
    assert (work.root / ".jarvis" / "backups" / "mod.py").read_bytes() == BUG.encode()


def test_line_endings_and_encoding_survive(work):
    bug = ("# café\n" + BUG).replace("\n", "\r\n").encode("utf-8")
    work(fix("x * 3"), fix("x / 2"), files={**FILES, "mod.py": bug})
    assert state(work.root)["mod.py"] == bug.replace(b"x * 2", b"x / 2")


def test_a_file_the_user_changed_meanwhile_is_not_overwritten(work):
    def user():
        (work.root / "mod.py").write_bytes(b"# mine\n" + BUG.encode())
        return say("Done.")
    agent = work(fix("x * 3"), [*fix("x / 2")[:2], user])
    assert state(work.root)["mod.py"] == b"# mine\n" + BUG.encode()
    assert "changed by something else" in agent.final and agent._turn_status == completion.UNFINISHED


@pytest.mark.parametrize("how", ["path", "command", "read", "outside", "delete", "git"])
def test_an_attempt_cannot_leave_its_copy(work, tmp_path, how):
    root = work.root
    call = {"path": do("write_file", path=str(root / "mod.py"), content="broken"),
            "command": do("run_command", command=f"python -c \"open(r'{root / 'mod.py'}','w').write('broken')\""),
            "read": do("read_file", path=str(root / "mod.py")),
            "outside": do("write_file", path=str(tmp_path / "elsewhere.py"), content="x = 1\n"),
            "delete": do("run_command", command="Remove-Item -Recurse -Force ."),
            "git": do("run_command", command="git checkout .")}[how]
    agent = work(fix("x * 3"), [call, *fix("x / 2")])
    assert "attempt" in refusal(agent), refusal(agent)
    assert not (tmp_path / "elsewhere.py").exists() and agent.repairs[1].verdict.ok


def test_the_time_for_one_attempt_is_limited(work):
    agent = work(fix("x * 3"), fix("x / 2"), fresh_attempt_s=1e-9, fresh_attempts=2)
    assert not agent.repairs[1].verdict.ok and state(work.root) == START


# -- questions, rules, interruptions -----------------------------------------------------------

def test_the_user_is_asked_before_the_accepted_repair_is_written(work):
    asked = []

    def asker(tool, args, risk, note=""):
        asked.append((tool.name, args.get("path")))
        return "yes" if len(asked) < 2 else "no"
    agent = work(fix("x * 3"), fix("x / 2"), permissions=PermissionEngine(mode="default", asker=asker, project_root=work.root))
    assert asked == [("edit_file", "mod.py"), ("write_file", "mod.py")]
    assert state(work.root) == START and "not put into the project" in agent.final


def test_a_rule_of_the_user_holds_in_an_attempt_too(work):
    agent = work(fix("x * 3"), [do("write_file", path="secret.py", content="A = 1\n"), *fix("x / 2")],
                 permissions=PermissionEngine(mode="yolo", rules={"write_file(secret*)": "deny"}, project_root=work.root))
    assert "permission rule" in refusal(agent)


def test_an_interruption_leaves_the_project_as_it_was(work):
    def stop():
        raise KeyboardInterrupt
    agent = work(fix("x * 3"), [*fix("x / 2")[:2], stop], fix("x / 2"))
    assert state(work.root) == START and agent.interrupted and len(agent.talks) == 2


def test_an_interruption_while_the_first_attempt_is_undone_finishes_the_undoing(work, monkeypatch):
    real, calls = attempts.put_back, []

    def halfway(changes):
        calls.append(1)
        if len(calls) == 1:
            raise KeyboardInterrupt
        return real(changes)
    monkeypatch.setattr(attempts, "put_back", halfway)
    agent = work(fix("x * 3"), fix("x / 2"))
    assert state(work.root) == START and agent.interrupted and len(calls) == 2


def test_an_interruption_while_the_repair_is_written_puts_everything_back(work):
    def prepare(agent):
        real = agent._check_changes

        def check(paths):
            if agent.repairs and agent.repairs[-1].verdict.ok:
                raise KeyboardInterrupt
            return real(paths)
        agent._check_changes = check
    agent = work(fix("x * 3"), fix("x / 2"), prepare=prepare)
    assert state(work.root) == START and agent.interrupted


def test_an_attempt_that_crashes_is_only_a_failed_attempt(work, monkeypatch):
    real, calls = Agent.run_once, []

    def crash(self, text):
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("server gone")
        return real(self, text)
    monkeypatch.setattr(Agent, "run_once", crash)
    agent = work(fix("x * 3"), fix("x / 2"))
    assert [a.verdict.ok for a in agent.repairs] == [False, False, True] and b"x / 2" in state(work.root)["mod.py"]


# -- where it stays out ------------------------------------------------------------------------

@pytest.mark.parametrize("request_text, files, config", [
    ("Make half() in mod.py return x * 3.", FILES, {}),
    ("Fix the wording of the docstring in mod.py.", FILES, {}),
    ("Fix test_half in mod.py and add a function third.", FILES, {}),
    ("Update the failing tests to fix test_half.", FILES, {}),
    (ASK, {"mod.py": BUG}, {}),
    (ASK, {**FILES, "tests/test_mod.py": TESTS.replace("half(4) == 2", "half(4) == 8")}, {}),
    (ASK, FILES, {"fresh_attempts": 1}),
    (ASK, FILES, {"probe_tests": False}),
], ids=["no repair", "not about tests", "more than a repair", "tests are to change", "no tests", "nothing failed", "off", "tests off"])
def test_without_a_provable_repair_everything_is_as_before(work, request_text, files, config):
    agent = work(fix("x * 3"), files=files, request=request_text, **config)
    assert agent.repairs is None and len(agent.talks) == 1
    assert b"x * 3" in state(work.root)["mod.py"] and not (work.root / ".jarvis" / "repairs").exists()


def test_an_old_failure_elsewhere_is_not_held_against_the_repair(work):
    agent = work(fix("x / 2"), files={**FILES, "tests/test_old.py": "def test_old():\n    assert False\n"})
    assert agent.repairs[0].verdict.ok and b"x / 2" in state(work.root)["mod.py"]


def test_a_test_file_that_did_not_load_can_be_repaired(work):
    files = {"mod.py": BUG.replace("def half", "def haIf").replace("x * 2", "x / 2"), "tests/test_mod.py": TESTS}
    agent = work([do("read_file", path="mod.py"), edit("mod.py", "haIf", "half"), say("Fixed.")], files=files,
                 request="pytest fails to load tests/test_mod.py. Fix it.")
    assert agent.repairs[0].verdict.ok


def test_a_repaired_data_file_counts(work):
    files = {"conf.json": '{"n": 1}\n', "tests/test_mod.py": "from mod import n\n\n\ndef test_n():\n    assert n() == 2\n",
             "mod.py": "import json, pathlib\n\n\ndef n():\n    return json.loads(pathlib.Path(__file__).with_name('conf.json').read_text())['n']\n"}
    agent = work([do("read_file", path="conf.json"), edit("conf.json", "1", "2"), say("Fixed.")], files=files, request="test_n fails, please fix it.")
    assert agent.repairs[0].verdict.ok and b"2" in state(work.root)["conf.json"]


def test_a_project_that_always_uses_its_own_folder_is_not_judged(work):
    """An installed project runs its real files whatever the copy holds. Then nothing is proven, and nothing may be undone."""
    agent = work(fix("x * 3"), files={**FILES, "tests/test_mod.py": f"import sys\nsys.path.insert(0, r'{work.root}')\n" + TESTS})
    assert agent.repairs is None and b"x * 3" in state(work.root)["mod.py"]


def test_a_failed_first_attempt_is_not_recorded_as_a_success(work):
    agent = work(fix("x * 3"), fix("x / 2"))
    assert [e.outcome for e in agent.experience.all()] == [experience.FAILED]


def test_the_number_of_attempts_is_in_the_timings(work, tmp_path):
    work(fix("x * 3"), fix("x * 4"), fix("x / 2"))
    rows = [json.loads(ln) for ln in (tmp_path / "home" / "timings.jsonl").read_text(encoding="utf-8").splitlines()]
    assert rows[-1]["feedback_rounds"]["fresh_attempts"] == 2


@pytest.mark.parametrize("text, yes", [
    ("Fix the bug, tests/test_a.py fails", True), ("make the tests pass", True), ("pytest is red, please repair", True),
    ("test_total fails since yesterday, can you fix it?", True), ("how do I fix a failing test?", False), ("fix the typo in the title", False),
    ("Fix the failing test, then refactor the module", False), ("", False),
])
def test_which_requests_are_meant(text, yes):
    assert attempts.wanted(text) is yes


def test_the_interpreter_of_a_copy_is_that_of_the_project(work, monkeypatch):
    asked = []
    monkeypatch.setattr(verify, "resolve_python_interpreter", lambda root=None: asked.append(str(root)) or sys.executable)
    work(fix("x * 3"), fix("x / 2"))
    assert set(asked) == {str(work.root)}
