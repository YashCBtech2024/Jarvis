"""What "completed" may be trusted to mean.

The eight cases of ml/reports/17-repo-and-coding-audit.md, run through the real agent loop with scripted model answers in small
projects, and what the fixes for them must not break. No model is used.
"""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys

import pytest

from jarvis.agent import Agent
from jarvis.brain import completion, experience, verify
from jarvis.config import DEFAULTS, Config
from jarvis.permissions import PermissionEngine
from jarvis.providers.base import TextDelta, ToolCallRequest, TurnDone


class Scripted:
    name, default_model = "scripted", "fake"

    def __init__(self, turns):
        self.turns = list(turns)

    def list_models(self):
        return ["fake"]

    def is_available(self):
        return True, "ok"

    def stream(self, messages, tools=None, **kw):
        if not self.turns:
            yield TurnDone(text="All done, it works.")
            return
        yield from self.turns.pop(0)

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


def python(code):
    return do("run_command", command=f'python -c "{code}"')


@pytest.fixture
def work(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    root = tmp_path / "project"

    def run(files, request, turns, **config):
        for name, text in files.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(text if isinstance(text, bytes) else text.encode("utf-8"))
        agent = Agent(config=Config({**DEFAULTS, **config}, root), provider=Scripted(turns), console=None, project_root=root,
                      permissions=PermissionEngine(mode="yolo"))
        agent.final = agent.run_turn(request)
        agent.label = agent.experience.all()[-1].outcome
        agent.feedback = [m["content"] for m in agent.messages if m["role"] == "user"][1:]
        return agent
    run.root = root
    return run


def starts(root, module="app"):
    return subprocess.run([sys.executable, "-B", "-c", f"import {module}"], cwd=root, capture_output=True).returncode == 0


LIB = {"lib.py": "def old(x):\n    return x + 1\n", "app.py": "from lib import old\n\n\ndef run():\n    return old(1)\n"}
RENAME = "Rename the function old to new in lib.py."
SHELL_RENAME = "p='lib.py';s=open(p).read();open(p,'w').write(s.replace('old','new'))"


def assert_caught(agent, root, module="app"):
    assert not starts(root, module), "the scene is wrong: the program works"
    assert agent._turn_status == completion.UNFINISHED
    assert "[not verified]" in agent.final and module in agent.final
    assert agent.label != experience.VERIFIED


# -- the cases of the audit -------------------------------------------------------------------

@pytest.mark.xfail(strict=True, reason="stage 2 of report 17, not approved yet: the repair log sees only the first round")
def test_every_repair_round_is_recorded(work):
    files = {"mod.py": "def half(x):\n    return x * 2\n", "tests/test_mod.py": "from mod import half\n\n\ndef test_half():\n    assert half(4) == 2\n"}
    agent = work(files, "Fix half() in mod.py so that the test passes.",
                 [edit("mod.py", "x * 2", "x * 3"), say("Fixed."), edit("mod.py", "x * 3", "x * 4"), say("Fixed."),
                  edit("mod.py", "x * 4", "x * 5"), say("Fixed.")])
    assert len(agent.repair.attempts) == 3


def test_a_caller_broken_by_a_rename_is_not_forgotten(work):
    agent = work(LIB, RENAME, [edit("lib.py", "def old", "def new"), say("Renamed."), do("read_file", path="lib.py"),
                               say("Renamed, everything works.")])
    assert_caught(agent, work.root)


def test_a_change_made_by_a_shell_command_is_noticed(work):
    agent = work(LIB, RENAME, [python(SHELL_RENAME), say("Renamed and verified, everything works.")])
    assert "lib.py" in agent.turn_record.files_changed
    assert_caught(agent, work.root)


def test_files_that_import_a_moved_module_are_checked(work):
    agent = work(LIB, "Move lib.py to core.py.", [do("move_path", source="lib.py", destination="core.py"), say("Moved, everything works.")])
    assert_caught(agent, work.root)


def test_a_change_made_by_a_subagent_is_checked(work):
    agent = work(LIB, RENAME, [do("run_subagent", agent_type="worker", task="Rename old to new in lib.py"), edit("lib.py", "def old", "def new"),
                               say("Renamed."), say("The subagent renamed it, everything works.")])
    assert_caught(agent, work.root)


def test_code_that_only_loads_is_not_a_verified_success(work):
    agent = work({"calc.py": "def area(w, h):\n    return 0\n"}, "Make area() in calc.py return the area of a rectangle.",
                 [edit("calc.py", "return 0", "return w + h"), say("Done, area() works.")])
    assert agent.label == experience.UNVERIFIED
    assert "[not tested]" in agent.final


def test_windows_line_endings_survive_and_the_first_version_is_kept(work):
    first = b"a = 1\r\nb = 2\r\nc = 3\r\n"
    agent = work({"win.py": first}, "Change a to 5 and b to 6 in win.py.",
                 [edit("win.py", "a = 1", "a = 5"), edit("win.py", "b = 2", "b = 6"), say("Changed a and b.")])
    assert (work.root / "win.py").read_bytes() == b"a = 5\r\nb = 6\r\nc = 3\r\n"
    assert agent.changes.originals["win.py"] == first
    assert (work.root / ".jarvis/backups/win.py").read_bytes() == first


OLD_FAILURE = {"mod.py": "def one():\n    return 1\n\n\ndef two():\n    return 3\n",
               "tests/test_mod.py": "import mod\n\n\ndef test_two():\n    assert mod.two() == 2\n\n\ndef test_one():\n    assert mod.one() == 1\n"}


def test_a_failure_from_before_the_change_does_not_block_it(work):
    agent = work(OLD_FAILURE, "Add a docstring to one() in mod.py. Change nothing else.",
                 [edit("mod.py", "def one():\n", 'def one():\n    """Return 1."""\n'), say("Added the docstring.")])
    assert agent._turn_status == completion.COMPLETED
    assert agent.feedback == []
    assert "test_two" in agent.final and "before" in agent.final        # said, not hidden
    assert (work.root / "mod.py").read_text().count("return 3") == 1


# -- what the fixes must not do ----------------------------------------------------------------

def test_a_new_failure_beside_an_old_one_still_blocks(work):
    agent = work(OLD_FAILURE, "Tidy up one() in mod.py.", [edit("mod.py", "return 1", "return 7"), say("Tidied up, it works.")])
    assert agent._turn_status == completion.UNFINISHED and "test_one" in agent.final


def test_an_old_failure_that_changed_is_not_excused(work):
    agent = work(OLD_FAILURE, "Tidy up two() in mod.py.", [edit("mod.py", "return 3", "return 9"), say("Tidied up, it works.")])
    assert agent._turn_status == completion.UNFINISHED


@pytest.mark.parametrize("how", ["a fixed path", "a file it opens"])
def test_a_copy_that_uses_the_real_project_excuses_nothing(work, tmp_path, how):
    """An installed project (pip install -e) loads the changed code even in a copy of the old state: the failure would look old."""
    root = str(tmp_path / "project")
    test = f"import sys\nsys.path.insert(0, {root!r})\nimport mod\n\n\ndef test_one():\n    assert mod.one() == 1\n" if how == "a fixed path" else \
        f"def test_one():\n    space = {{}}\n    exec(open({root!r} + '/mod.py').read(), space)\n    assert space['one']() == 1\n"
    agent = work({"mod.py": "def one():\n    return 1\n", "tests/test_mod.py": test + "# mod\n"}, "Tidy up one() in mod.py.",
                 [edit("mod.py", "return 1", "return 7"), say("Tidied up, it works.")])
    assert agent._turn_status == completion.UNFINISHED and "failed before" not in agent.final


def test_deleting_the_data_a_test_needs_is_not_an_old_failure(work):
    files = {"mod.py": "def load():\n    return open('data.txt').read()\n", "data.txt": "hello",
             "tests/test_mod.py": "from mod import load\n\n\ndef test_load():\n    assert load() == 'hello'\n"}
    agent = work(files, "Tidy up mod.py.", [python("import os; os.remove('data.txt')"), edit("mod.py", "def load():\n", "def load():\n    # the greeting\n"),
                                            say("Tidied up, it works.")])
    assert agent._turn_status == completion.UNFINISHED and "failed before" not in agent.final
    assert agent.turn_record.files_changed == ["mod.py"]


def test_a_large_project_is_compared_without_its_ignored_files(work, monkeypatch):
    from jarvis.brain import changes
    monkeypatch.setattr(changes, "COPY_BYTES", 5000)
    agent = work({**OLD_FAILURE, ".gitignore": "*.bin\n", "weights.bin": "x" * 9000}, "Add a docstring to one() in mod.py.",
                 [edit("mod.py", "def one():\n", 'def one():\n    """Return 1."""\n'), say("Added the docstring.")])
    assert agent._turn_status == completion.COMPLETED and "test_two" in agent.final


def test_after_a_restart_the_tasks_own_tests_are_still_its_own(work):
    test = "from mod import half\n\n\ndef test_half():\n    assert half(4) == 2\n"
    agent = work({"mod.py": "def half(x):\n    return x * 2\n"}, "Fix half() in mod.py and add a test.",
                 [edit("mod.py", "x * 2", "x / 2"), do("write_file", path="tests/test_mod.py", content=test), say("Fixed, the test passes.")])
    assert agent._run_checks(agent._task_modified_paths).level == "own tests"
    agent.changes.reset()                                            # what a restart loses
    assert agent._run_checks(agent._task_modified_paths).level == "own tests"


def test_a_subagent_does_not_replace_the_first_version(work):
    agent = work({"win.py": "a = 1\nb = 2\n"}, "Change a to 5 and b to 6 in win.py.",
                 [edit("win.py", "a = 1", "a = 5"), do("run_subagent", agent_type="worker", task="Change b to 6 in win.py"), edit("win.py", "b = 2", "b = 6"),
                  say("Changed."), say("Both are changed.")])
    assert (work.root / "win.py").read_bytes() == b"a = 5\nb = 6\n"
    assert (work.root / ".jarvis/backups/win.py").read_bytes() == b"a = 1\nb = 2\n" == agent.changes.originals["win.py"]


def test_a_plan_step_is_not_held_up_by_an_old_import_error(work):
    from types import SimpleNamespace

    from jarvis.tools.plan_tools import _prove
    agent = work({"broken.py": "import not_installed_anywhere\n\nX = 1\n"}, "Set X to 2 in broken.py.", [edit("broken.py", "X = 1", "X = 2"), say("Set.")])
    assert _prove(agent, SimpleNamespace(acceptance="X is 2"))[0] is not False
    (work.root / "broken.py").write_text("import something_else_missing\n")
    agent.changes.seen_before.clear()
    assert _prove(agent, SimpleNamespace(acceptance="X is 2"))[0] is False


def test_a_correct_rename_completes(work):
    agent = work(LIB, RENAME, [edit("lib.py", "def old", "def new"), do("multi_edit", path="app.py", edits=[
        {"old_text": "import old", "new_text": "import new"}, {"old_text": "return old(1)", "new_text": "return new(1)"}]), say("Renamed.")])
    assert starts(work.root) and agent._turn_status == completion.COMPLETED and agent.feedback == []


def test_a_command_that_changes_nothing_adds_nothing(work):
    agent = work(LIB, "Does app.py work?", [python("import app; print(app.run())"), say("Yes, it works.")])
    assert agent.turn_record.files_changed == [] and agent.final == "Yes, it works." and agent._turn_status == completion.COMPLETED


def test_data_written_by_a_program_is_not_a_code_change(work):
    agent = work(LIB, "Run the program and store the result.", [python("open('result.json','w').write('1')"), say("Done, it works.")])
    assert agent.turn_record.files_changed == [] and agent.final == "Done, it works."


def test_tests_from_before_count_as_proof_and_own_tests_do_not(work):
    files = {"mod.py": "def half(x):\n    return x * 2\n", "tests/test_mod.py": "from mod import half\n\n\ndef test_half():\n    assert half(4) == 2\n"}
    agent = work(files, "Fix half() in mod.py so that the test passes.", [edit("mod.py", "x * 2", "x / 2"), say("Fixed.")])
    assert agent.label == experience.VERIFIED and "[not" not in agent.final
    agent = work({"area.py": "def area(w, h):\n    return 0\n"}, "Make area() in area.py right, with a test.",
                 [edit("area.py", "return 0", "return w + h"), do("write_file", path="tests/test_area.py", content="import area\n\n\ndef test_it():\n    assert area.area(2, 2) == 4\n"),
                  say("Fixed.")])
    assert agent._turn_status == completion.COMPLETED and agent.label == experience.UNVERIFIED


def test_an_unfinished_task_is_never_a_verified_success(work):
    files = {"mod.py": "def one():\n    return 1\n", "tests/test_mod.py": "import mod\n\n\ndef test_one():\n    assert mod.one() == 1\n"}
    agent = work(files, "Write notes.md and add a docstring to one() in mod.py.",
                 [edit("mod.py", "def one():\n", 'def one():\n    """Return 1."""\n'), say("Done.")])
    assert agent._turn_status == completion.UNFINISHED and agent.label != experience.VERIFIED


def test_a_deleted_module_is_missed_by_those_who_import_it(work):
    agent = work(LIB, "Delete lib.py.", [do("delete_path", path="lib.py"), say("Deleted, everything works.")])
    assert_caught(agent, work.root)


def test_a_relative_import_of_a_moved_module_is_found(work):
    files = {"pkg/__init__.py": "", "pkg/tools.py": "def f():\n    return 1\n", "pkg/main.py": "from .tools import f\n\nVALUE = f()\n"}
    agent = work(files, "Rename pkg/tools.py to pkg/helpers.py.",
                 [do("move_path", source="pkg/tools.py", destination="pkg/helpers.py"), say("Moved, everything works.")])
    assert_caught(agent, work.root, "pkg.main")


def test_rerunning_a_command_after_a_change_by_a_script_is_not_a_repeat(work):
    check = 'python -c "import lib; lib.new"'
    agent = work({"lib.py": "def old():\n    return 1\n"}, RENAME,
                 [do("run_command", command=check), do("run_command", command=check), python(SHELL_RENAME), do("run_command", command=check), say("Renamed.")])
    last = [m["content"] for m in agent.messages if m["role"] == "tool"][-1]
    assert "Not run" not in last


@pytest.mark.parametrize("raw, old, new, want", [
    ("name = 'Zoë'\r\n".encode("cp1252"), "name", "who", "who = 'Zoë'\r\n".encode("cp1252")),
    (b"\xef\xbb\xbfa = 1\n", "a = 1", "a = 2", b"\xef\xbb\xbfa = 2\n"),
    (b"a = 1\nb = 2\r\nc = 3\r\n", "b = 2", "b = 3", b"a = 1\nb = 3\r\nc = 3\r\n"),
    (b"a = 1\nb = 2\n", "a = 1", "a = 1\r\nx = 1", b"a = 1\nx = 1\nb = 2\n"),
])
def test_an_edit_changes_only_what_it_should(ctx, raw, old, new, want):
    from jarvis.tools.files import EditFile
    path = ctx.project_root / "f.py"
    path.write_bytes(raw)
    assert EditFile().run(ctx, {"path": "f.py", "old_text": old, "new_text": new}).ok
    assert path.read_bytes() == want


# -- the sign-up check works on a copy ------------------------------------------------------------

APP = '''import os, sqlite3
from flask import Flask, request, redirect
app = Flask(__name__)
DB = {db}

def conn():
    c = sqlite3.connect(DB)
    c.execute("create table if not exists users (username text, password text)")
    return c

@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        with conn() as c:
            c.execute("insert into users values (?, ?)", (request.form["username"], request.form["password"]))
    return "ok"

@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        row = conn().execute("select 1 from users where username=? and password=?", (request.form["username"], request.form["password"])).fetchone()
        return "welcome" if row else "invalid"
    return "ok"
'''


@pytest.mark.parametrize("where", ["beside the file", "absolute"])
def test_the_sign_up_check_leaves_the_real_database_alone(tmp_path, where):
    pytest.importorskip("flask")
    real = tmp_path / "users.db"
    with sqlite3.connect(real) as c:
        c.execute("create table users (username text, password text)")
    c.close()
    db = 'os.path.join(os.path.dirname(os.path.abspath(__file__)), "users.db")' if where == "beside the file" else repr(str(real))
    (tmp_path / "app.py").write_text(APP.format(db=db), encoding="utf-8")
    probes = verify.flow_probe(["app.py"], tmp_path)
    c = sqlite3.connect(real)
    assert c.execute("select count(*) from users").fetchone()[0] == 0
    c.close()
    assert [p.ok for p in probes] == ([True] if where == "beside the file" else [])       # not possible without the real data: not done
    assert not [n for n in os.listdir(tmp_path) if n not in ("app.py", "users.db", "__pycache__")]


def test_opening_the_pages_leaves_the_project_alone(tmp_path):
    (tmp_path / "app.py").write_text("""from flask import Flask
app = Flask(__name__)

@app.route("/")
def home():
    with open("visits.txt", "a") as fh:
        fh.write("x")
    return "hello"
""", encoding="utf-8")
    probes = verify.web_probe(["app.py"], tmp_path)
    assert [(p.ok, p.level) for p in probes] == [(True, "loads")]
    assert [n for n in os.listdir(tmp_path) if n != "__pycache__"] == ["app.py"]


def test_an_old_failure_that_names_a_path_is_recognised(work):
    files = {"mod.py": "def one():\n    return 1\n\n\ndef load():\n    import os\n    return open(os.path.abspath('missing.txt')).read()\n",
             "tests/test_mod.py": "import mod\n\n\ndef test_load():\n    assert mod.load()\n"}
    agent = work(files, "Add a docstring to one() in mod.py.", [edit("mod.py", "def one():\n", 'def one():\n    """Return 1."""\n'), say("Added the docstring.")])
    assert agent._turn_status == completion.COMPLETED and "test_load" in agent.final
