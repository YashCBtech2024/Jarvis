"""Image generation, request routing, and the time-waste fixes.

Covers the three problems found in a real desktop task:
  1. "generate an image" had no tool behind it;
  2. the fallback was a Pillow script drawing circles;
  3. "write one small script" took 18 minutes - the full test suite ran four
     times inside verification, and a search crawled 8,500 gitignored files.

Most tests use a fake image server. One test runs the real local model and is
skipped when ml/imagegen is not installed.
"""

from __future__ import annotations

import json
import struct
import zlib
from pathlib import Path

import pytest

from jarvis import imagegen
from jarvis.brain import timing, verify, visual
from jarvis.permissions import PermissionEngine
from jarvis.tools import default_registry
from jarvis.tools.base import ToolContext
from test_agent_loop import ScriptedProvider, make_agent, text_turn, tool_turn


def tiny_png(w=8, h=8) -> bytes:
    raw = b"".join(b"\x00" + b"\x40\x80\xc0" * w for _ in range(h))
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


class FakeServer:
    """Stands in for ImageServer: records requests, reports progress, returns a PNG."""

    def __init__(self, fail=None, cancel_at=None):
        self.requests = []
        self.fail = fail
        self.cancel_at = cancel_at

    def generate(self, req, progress=None, cancelled=None):
        self.requests.append(req)
        for i in range(1, 5):
            if progress:
                progress(f"sampling step {i}/4", i / 4)
            if self.cancel_at == i:
                raise imagegen.ImageGenCancelled("cancelled")
        if self.fail:
            raise self.fail
        return imagegen.GenResult(
            png=tiny_png(req.width // 64, req.height // 64), seed=req.seed if req.seed >= 0 else 1234,
            width=req.width, height=req.height, model="FakeModel.safetensors", generate_s=1.5,
            total_s=2.0, startup_s=0.0, ram_peak_mib=100, vram_peak_mib=2000, vram_before_mib=500,
            stages={"sampling": 1.4})


@pytest.fixture
def fake_backend(monkeypatch):
    server = FakeServer()
    monkeypatch.setattr(imagegen, "status", lambda: {"available": True, "reason": "", "runtime": "x", "models": ["m"]})
    monkeypatch.setattr(imagegen, "get_server", lambda config=None: server)
    return server


class ProgressConsole:
    def __init__(self, cancel_after=None):
        self.events = []
        self.cancel_after = cancel_after

    def tool_progress(self, label, fraction=None):
        self.events.append((label, fraction))
        if self.cancel_after and len(self.events) >= self.cancel_after:
            raise KeyboardInterrupt


def run_tool(config, project, args, console=None):
    tool = default_registry().get("generate_image")
    return tool.run(ToolContext(config=config, project_root=project, console=console), args)


# -- routing -------------------------------------------------------------------------------


@pytest.mark.parametrize("text, kind", [
    ("Generate an image of a futuristic AI interface", visual.IMAGE_GENERATION),
    ("make me a logo for Jarvis", visual.IMAGE_GENERATION),
    ("create a picture of a gearbox using python", visual.IMAGE_GENERATION),
    ("restyle images/logo.png as a watercolor", visual.IMAGE_EDITING),
    ("draw a flowchart of the login process", visual.DIAGRAM),
    ("plot monthly sales from data.csv as a bar chart", visual.DATA_VISUALIZATION),
    ("design a 3D printable bracket with two M5 holes", visual.CAD),
    ("write a python script that renames files by date", visual.CODE),
    ("what does this function do?", visual.NONE),
])
def test_requests_are_routed_to_the_right_capability(text, kind):
    assert visual.classify(text).kind == kind


def test_a_short_yes_continues_the_previous_image_request():
    first = visual.classify("Generate an image of Jarvis")
    assert visual.follow_up("Sure go with the 2nd option", first).kind == visual.IMAGE_GENERATION
    assert visual.follow_up("now write a parser for the config file and test it thoroughly", first).kind != visual.IMAGE_GENERATION


def test_the_note_is_honest_when_image_generation_is_unavailable():
    route = visual.classify("generate an image of a cat")
    note = visual.note_for(route, {"available": False, "reason": "no model installed"})
    assert "not available" in note.lower() or "unavailable" in note.lower()
    assert "drawing script" in note.lower() or "pillow" in note.lower()
    assert "generate_image" in visual.note_for(route, {"available": True})


def test_a_drawing_script_is_recognised_as_a_substitute_only_for_picture_requests():
    pic = visual.classify("generate an image of a robot")
    code = visual.classify("write a python script that draws a bar chart of sales")
    script = {"path": "draw_robot.py", "content": "from PIL import Image, ImageDraw\nd = ImageDraw.Draw(img)\n"}
    assert visual.substitutes_drawing(pic, "write_file", script)
    assert not visual.substitutes_drawing(code, "write_file", script)
    assert not visual.substitutes_drawing(pic, "write_file", {"path": "notes.md", "content": "ImageDraw"})
    assert not visual.substitutes_drawing(pic, "generate_image", {"prompt": "robot"})


def test_the_agent_refuses_a_drawing_script_in_place_of_a_requested_picture(config, project, fake_backend):
    provider = ScriptedProvider([
        tool_turn("write_file", {"path": "robot.py", "content": "from PIL import ImageDraw\n"}),
        tool_turn("generate_image", {"prompt": "a friendly robot, studio lighting", "path": "art/robot.png"}),
        text_turn("Saved art/robot.png."),
    ])
    agent = make_agent(config, provider)
    agent.run_turn("generate an image of a friendly robot")

    assert not (project / "robot.py").exists()
    assert (project / "art" / "robot.png").read_bytes().startswith(b"\x89PNG")
    tool_msgs = [m for m in agent.messages if m.get("role") == "tool"]
    assert "generate_image" in tool_msgs[0]["content"]
    # The model was told what kind of request this is, in the user message.
    first_user = next(m for m in agent.messages if m.get("role") == "user")
    assert "generate_image" in first_user["content"]


def test_without_image_generation_a_drawing_script_the_user_chose_is_allowed(config, project, monkeypatch):
    monkeypatch.setattr(imagegen, "status", lambda: {"available": False, "reason": "not installed"})
    provider = ScriptedProvider([
        text_turn("Image generation is not installed here. I could write a Pillow script instead."),
        tool_turn("write_file", {"path": "robot.py", "content": "from PIL import ImageDraw\n"}),
        text_turn("Wrote robot.py."),
    ])
    agent = make_agent(config, provider)
    agent.run_turn("generate an image of a robot")
    assert "not available" in next(m for m in agent.messages if m.get("role") == "user")["content"]
    agent.run_turn("ok, do the pillow version")
    assert (project / "robot.py").exists()


def test_asking_for_the_script_itself_is_not_a_continuation():
    first = visual.classify("generate an image of a robot")
    assert visual.follow_up("ok, do the pillow version", first).kind != visual.IMAGE_GENERATION
    assert visual.follow_up("make it darker", first).kind == visual.IMAGE_GENERATION


def test_ordinary_coding_requests_get_no_routing_note(config, project):
    agent = make_agent(config, ScriptedProvider([text_turn("ok")]))
    agent.run_turn("rename the greet function to hello")
    first_user = next(m for m in agent.messages if m.get("role") == "user")
    assert first_user["content"] == "rename the greet function to hello"


# -- the generate_image tool --------------------------------------------------------------


def test_generate_image_saves_a_png_inside_the_project_and_reports_it(config, project, fake_backend):
    console = ProgressConsole()
    result = run_tool(config, project, {"prompt": "a lighthouse at dusk", "width": 700, "height": 300}, console)
    assert result.ok, result.content
    info = result.metadata["image"]
    assert info["path"] == "images/lighthouse-at-dusk.png"
    assert (project / info["path"]).read_bytes().startswith(b"\x89PNG")
    assert (info["width"], info["height"]) == (704, 320)          # snapped to multiples of 64
    assert info["vram_peak_mib"] == 2000 and info["seconds"] == 2.0
    assert console.events[-1] == ("sampling step 4/4", 1.0)
    assert "lowres" in fake_backend.requests[0].negative_prompt   # quality negatives always added


def test_generate_image_never_overwrites(config, project, fake_backend):
    (project / "pic.png").write_bytes(b"precious")
    result = run_tool(config, project, {"prompt": "x", "path": "pic.png"})
    assert result.ok
    assert (project / "pic.png").read_bytes() == b"precious"
    assert result.metadata["image"]["path"] == "pic-2.png"


def test_generate_image_stays_inside_the_project(config, project, fake_backend, tmp_path_factory):
    outside = tmp_path_factory.mktemp("elsewhere") / "x.png"      # the project fixture IS tmp_path
    result = run_tool(config, project, {"prompt": "x", "path": str(outside)})
    assert not result.ok and "outside the project" in result.content
    assert not outside.exists()
    result = run_tool(config, project, {"prompt": "x", "input_image": str(outside)})
    assert not result.ok


def test_generate_image_reports_unavailable_honestly(config, project, monkeypatch):
    monkeypatch.setattr(imagegen, "status", lambda: {"available": False, "reason": "no image model in ml/imagegen/models"})
    result = run_tool(config, project, {"prompt": "x"})
    assert not result.ok
    assert "not installed" in result.content and "drawing script" in result.content
    config.set("image_backend", "off")
    assert "turned off" in run_tool(config, project, {"prompt": "x"}).content


def test_generate_image_failure_and_a_dying_server_are_reported_not_raised(config, project, monkeypatch):
    monkeypatch.setattr(imagegen, "status", lambda: {"available": True})
    for exc in (imagegen.ImageGenError("out of memory"), ConnectionError("server went away")):
        monkeypatch.setattr(imagegen, "get_server", lambda config=None, e=exc: FakeServer(fail=e))
        result = run_tool(config, project, {"prompt": "x"})
        assert not result.ok and "image generation failed" in result.content
    assert not list(project.rglob("*.png"))


def test_cancelling_stops_generation_and_writes_nothing(config, project, monkeypatch):
    monkeypatch.setattr(imagegen, "status", lambda: {"available": True})
    monkeypatch.setattr(imagegen, "get_server", lambda config=None: FakeServer(cancel_at=2))
    with pytest.raises(KeyboardInterrupt):
        run_tool(config, project, {"prompt": "x"})
    assert not list(project.rglob("*.png"))


def test_img2img_passes_the_input_picture(config, project, fake_backend):
    (project / "in.png").write_bytes(tiny_png())
    result = run_tool(config, project, {"prompt": "as a watercolor", "input_image": "in.png", "strength": 0.4})
    assert result.ok
    req = fake_backend.requests[0]
    assert req.init_image == tiny_png() and req.strength == 0.4 and req.size_from_input


def test_generate_image_needs_approval_like_any_edit(config, project):
    engine = PermissionEngine(mode="default", asker=lambda *a, **k: "no")
    tool = default_registry().get("generate_image")
    decision = engine.check(tool, {"prompt": "x", "path": "images/x.png"})
    assert not decision.allowed and decision.asked
    assert PermissionEngine(mode="acceptEdits").check(tool, {"prompt": "x", "path": "images/x.png"}).allowed


# -- time accounting -------------------------------------------------------------------------


def test_every_turn_records_where_its_time_went(config, project):
    provider = ScriptedProvider([
        tool_turn("read_file", {"path": "src/app.py"}),
        text_turn("It greets."),
    ])
    agent = make_agent(config, provider)
    agent.run_turn("what does src/app.py do?")
    t = agent.last_timings
    assert t["model_calls"] == 2 and t["tool_calls"] == 1
    assert t["tools"]["read_file"]["count"] == 1
    assert t["total_s"] >= t["model_s"]
    assert t["steps"] == 2 and t["status"]
    home = Path(__import__("os").environ["JARVIS_HOME"])
    record = json.loads((home / "timings.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert record["request"] == "what does src/app.py do?"


def test_test_runs_inside_verification_are_counted():
    with timing.TurnTimings("x") as t:
        timing.report_test_run(3.5)
    timing.report_test_run(9.0)                       # after the turn: not counted
    record = t.finish()
    assert record["test_runs"] == 1 and record["test_s"] == 3.5
    assert "tests 3.5s (1 runs)" in t.summary_line()


def test_the_system_prompt_stays_the_same_within_a_turn(config, project):
    """A new top-level file used to change the prompt's start mid-task, so the
    model server's prompt cache missed on every later step."""
    seen = []

    class Recorder(ScriptedProvider):
        def stream(self, messages, tools=None, **kw):
            seen.append(messages[0]["content"])
            yield from super().stream(messages, tools, **kw)

    provider = Recorder([
        tool_turn("write_file", {"path": "newdir/new.py", "content": "x = 1\n"}),
        text_turn("Created newdir/new.py."),
        text_turn("Second turn."),
    ])
    agent = make_agent(config, provider)
    agent.run_turn("create newdir/new.py")
    assert len(seen) >= 2 and seen[0] == seen[1]            # same prompt within the turn
    agent.run_turn("and now?")
    assert "newdir" in seen[-1] and "newdir" not in seen[0]  # a new turn takes a fresh snapshot


def test_an_empty_final_answer_is_asked_for_once(config, project):
    provider = ScriptedProvider([
        tool_turn("read_file", {"path": "src/app.py"}),
        text_turn(""),                      # ended inside its thinking
        text_turn("src/app.py defines greet and farewell."),
    ])
    agent = make_agent(config, provider)
    assert agent.run_turn("what is in src/app.py?") == "src/app.py defines greet and farewell."
    assert agent.last_timings["feedback_rounds"]["empty_answer"] == 1
    # Never more than once: a model that stays silent ends the turn.
    agent2 = make_agent(config, ScriptedProvider([text_turn(""), text_turn(""), text_turn("late")]))
    agent2.run_turn("hello?")
    assert len(agent2.provider.calls) == 2


def test_rewriting_a_file_with_the_same_content_says_nothing_changed(ctx, project):
    tool = default_registry().get("write_file")
    assert tool.run(ctx, {"path": "pkg/__init__.py", "content": "x = 1\n"}).ok
    again = tool.run(ctx, {"path": "pkg/__init__.py", "content": "x = 1\n"})
    assert again.ok and again.content.startswith("no change") and again.metadata["unchanged"]


def test_the_same_successful_call_is_not_repeated_forever(config, project):
    """Thirty identical writes of one __init__.py ended a real multi-file task."""
    same = {"path": "inventory/__init__.py", "content": "from .models import Item\n"}
    provider = ScriptedProvider([tool_turn("write_file", same) for _ in range(6)] + [
        tool_turn("write_file", {"path": "inventory/store.py", "content": "class Store: ...\n"}),
        tool_turn("write_file", same),         # after a real change: allowed again
        text_turn("Wrote both files."),
    ])
    agent = make_agent(config, provider)
    agent.run_turn("create the inventory package")
    results = [m["content"] for m in agent.messages if m.get("role") == "tool"]
    # created (a real change) -> two harmless "no change" -> then refused
    assert results[0].startswith("created") and results[1].startswith("no change")
    assert results[2].startswith("no change")
    assert sum(r.startswith("Error: Not run: this exact write_file") for r in results[:6]) == 3
    assert "create the inventory package" in results[3]           # says what is still to do
    assert (project / "inventory" / "store.py").exists()
    assert "Not run: this exact" not in results[7]                 # new state, not refused
    assert agent.last_timings["feedback_rounds"]["repeat_blocked"] == 3


def test_a_refused_repeat_changes_the_next_request_and_a_stuck_model_is_stopped(config, project):
    """A real run sent the same refused search eleven times in a row."""
    temps = []

    class Recorder(ScriptedProvider):
        def stream(self, messages, tools=None, *, temperature=None, **kw):
            temps.append(temperature)
            yield from super().stream(messages, tools, temperature=temperature, **kw)

    search = {"pattern": "greet"}
    provider = Recorder([tool_turn("search_code", search) for _ in range(12)] + [text_turn("x")])
    agent = make_agent(config, provider)
    answer = agent.run_turn("where is greet defined?")
    results = [m["content"] for m in agent.messages if m.get("role") == "tool"]
    # three real searches, then refusals that hand back the earlier result ...
    assert "Not run: this exact search_code" in results[3] and "app.py" in results[3]
    assert temps[4] == 0.8 and temps[1] == temps[0]           # ... and sample the next step hotter
    # ... the fourth refusal in a row asks for another approach, once, and then the turn ends with an honest report
    assert "going round in circles" in results[2 + agent.MAX_BLOCKED_IN_A_ROW]
    assert len(results) == len(provider.calls) == 3 + 2 * agent.MAX_BLOCKED_IN_A_ROW
    assert "not finished" in answer and "same search_code call" in answer


def test_searches_that_differ_only_in_context_count_as_the_same(config, project):
    turns = [tool_turn("search_code", {"pattern": "greet", "mode": "content", "context": c})
             for c in (5, 10, 15, 20, 30)] + [text_turn("found it")]
    agent = make_agent(config, ScriptedProvider(turns))
    agent.run_turn("find greet")
    results = [m["content"] for m in agent.messages if m.get("role") == "tool"]
    assert "context is capped at 5 lines; you asked for 10" in results[1]
    assert "Not run: this exact search_code" in results[3]


def test_runaway_thinking_is_cut_and_the_next_action_asked_for(config, project):
    from jarvis.providers.base import ThinkingDelta
    closed = []

    class Overthinker(ScriptedProvider):
        def stream(self, messages, tools=None, **kw):
            self.calls.append({"messages": messages})
            if len(self.calls) == 1:
                try:
                    for _ in range(100_000):
                        yield ThinkingDelta("hmm, let me reconsider. ")
                finally:
                    closed.append(True)          # the stream was closed, not drained
                return
            yield from text_turn("Done: greet is in src/app.py.")

    config.set("max_thinking_chars", 2000)
    agent = make_agent(config, Overthinker([]))
    assert agent.run_turn("where is greet?") == "Done: greet is in src/app.py."
    assert closed == [True]
    assert agent.last_timings["feedback_rounds"]["thinking_cut"] == 1
    assert agent.last_timings["calls"][0]["thinking_chars"] < 2100


def test_the_session_title_is_asked_for_without_thinking(monkeypatch):
    """The desktop stayed busy ~100 s after a 37 s turn while the model
    thought about a 3-6 word title."""
    from jarvis.providers.llamacpp import LlamaCppProvider
    from jarvis.providers.openai_compat import OpenAICompatProvider
    sent = []

    class Resp:
        def raise_for_status(self): pass
        def json(self): return {"choices": [{"message": {"content": "Glowing Blue Logo"}}]}

    p = OpenAICompatProvider("http://127.0.0.1:1")
    monkeypatch.setattr(p._session, "post", lambda url, json, **kw: sent.append(json) or Resp())
    assert p.complete([{"role": "user", "content": "x"}], max_tokens=48, think=False) == "Glowing Blue Logo"
    assert sent[-1]["max_tokens"] == 48 and "chat_template_kwargs" not in sent[-1]   # unknown server
    assert LlamaCppProvider.template_thinking_switch is True

    class OldProvider(ScriptedProvider):          # written before the options existed
        def complete(self, messages, *, model=None):
            return "Old Style Title"

    class Session:
        title = ""
        def first_user_text(self): return "make a logo"
        def set_title(self, t): self.title = t

    from jarvis.agent import Agent
    agent = type("A", (), {})()
    agent.session, agent.provider, agent.config = Session(), OldProvider([]), {"model": "m"}
    Agent.ensure_title(agent)
    assert agent.session.title == "Old Style Title"


def test_rerunning_tests_after_a_fix_is_never_refused(config, project):
    run = {"command": "python -c \"print('ok')\""}
    turns = []
    for i in range(4):
        turns += [tool_turn("run_command", run),
                  tool_turn("write_file", {"path": f"f{i}.py", "content": f"x = {i}\n"})]
    agent = make_agent(config, ScriptedProvider(turns + [text_turn("done")]))
    agent.run_turn("fix and retest")
    results = [m["content"] for m in agent.messages if m.get("role") == "tool"]
    assert not any("Not run: this exact" in r for r in results)


def test_llama_stream_reports_tokens_and_thinking(monkeypatch):
    from jarvis.providers.base import ThinkingDelta, TurnDone
    from jarvis.providers.openai_compat import OpenAICompatProvider

    lines = [
        'data: {"choices":[{"delta":{"reasoning_content":"Let me check."}}]}',
        'data: {"choices":[{"delta":{"content":"Done."}}]}',
        'data: {"choices":[],"usage":{"prompt_tokens":8892,"completion_tokens":66},'
        '"timings":{"prompt_ms":169.2,"predicted_ms":1900.5,"cache_n":8740}}',
        "data: [DONE]",
    ]

    class Resp:
        status_code = 200
        def iter_lines(self, decode_unicode=True):
            return iter(lines)
        def close(self):
            pass

    sent = {}
    p = OpenAICompatProvider("http://127.0.0.1:1/v1")
    p.include_usage = True
    monkeypatch.setattr(p._session, "post", lambda url, json=None, **kw: sent.update(json) or Resp())
    events = list(p.stream([{"role": "user", "content": "hi"}]))
    assert sent["stream_options"] == {"include_usage": True}
    assert any(isinstance(e, ThinkingDelta) and e.text == "Let me check." for e in events)
    done = events[-1]
    assert isinstance(done, TurnDone) and done.text == "Done." and done.thinking == "Let me check."
    assert done.usage["prompt_tokens"] == 8892 and done.usage["cached_tokens"] == 8740
    # Servers not known to support it are not sent the field.
    sent.clear()
    plain = OpenAICompatProvider("http://127.0.0.1:1/v1")
    monkeypatch.setattr(plain._session, "post", lambda url, json=None, **kw: sent.update(json) or Resp())
    list(plain.stream([{"role": "user", "content": "hi"}]))
    assert "stream_options" not in sent


# -- verification runs the tests that matter, not the whole suite ----------------------------


def _mini_repo(root: Path) -> Path:
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "__init__.py").write_text("")
    (root / "pkg" / "core.py").write_text("def f():\n    return 1\n")
    (root / "pkg" / "api.py").write_text("from pkg.core import f\n")
    (root / "tests").mkdir()
    (root / "tests" / "test_core.py").write_text("from pkg import core\n")
    (root / "tests" / "test_api.py").write_text("import pkg.api\n")
    (root / "tests" / "test_other.py").write_text("def test_x():\n    pass\n")
    (root / "standalone.py").write_text("print('hi')\n")
    return root


def test_related_tests_follow_imports(tmp_path):
    root = _mini_repo(tmp_path / "r")
    names = lambda paths: sorted(Path(p).name for p in paths)
    assert names(verify.related_tests(["pkg/core.py"], root)) == ["test_api.py", "test_core.py"]
    assert names(verify.related_tests(["pkg/api.py"], root)) == ["test_api.py"]
    assert verify.related_tests(["standalone.py"], root) == []        # a new script has no tests
    assert verify.related_tests(["README.md"], root) == []
    assert verify.related_tests(["tests/conftest.py"], root) is None  # suite-wide: run everything
    assert names(verify.related_tests(["tests/test_other.py"], root)) == ["test_other.py"]


def test_a_standalone_script_does_not_trigger_the_whole_suite(tmp_path, monkeypatch):
    root = _mini_repo(tmp_path / "r")
    real_run = verify.subprocess.run
    pytest_runs = []

    def spy(cmd, **kw):
        if "pytest" in cmd:
            pytest_runs.append(cmd)
            return type("P", (), {"returncode": 0, "stdout": "1 passed", "stderr": ""})()
        return real_run(cmd, **kw)

    monkeypatch.setattr(verify.subprocess, "run", spy)
    assert verify.test_probe(["standalone.py"], root) == []
    assert not pytest_runs
    verify.test_probe(["pkg/core.py"], root)
    assert pytest_runs and sorted(Path(a).name for a in pytest_runs[-1] if a.endswith(".py")) == [
        "test_api.py", "test_core.py"]                 # only the tests that import it
    verify.test_probe(["standalone.py"], root, scope="all")
    assert not any(a.endswith(".py") for a in pytest_runs[-1])   # "all": the whole suite, as before


# -- search respects .gitignore ---------------------------------------------------------------


def test_search_and_glob_skip_gitignored_files_unless_asked(tmp_path):
    root = tmp_path / "proj"
    (root / "src").mkdir(parents=True)
    (root / "src" / "a.py").write_text("needle = 1\n")
    (root / "private").mkdir()
    (root / "private" / "secret.py").write_text("needle = 2\n")
    (root / ".gitignore").write_text("private/\n")
    reg = default_registry()
    from jarvis.config import DEFAULTS, Config
    ctx = ToolContext(config=Config(dict(DEFAULTS), root), project_root=root)
    found = reg.get("search_code").run(ctx, {"pattern": "needle"})
    assert "a.py" in found.content and "secret.py" not in found.content
    found = reg.get("search_code").run(ctx, {"pattern": "needle", "include_ignored": True})
    assert "secret.py" in found.content
    globbed = reg.get("glob_files").run(ctx, {"pattern": "**/*.py"})
    assert "a.py" in globbed.content and "secret.py" not in globbed.content


# -- the desktop shows the picture itself -----------------------------------------------------


def test_desktop_serves_project_images_and_sends_them_with_the_result(tmp_path, monkeypatch):
    from jarvis.desktop.server import DesktopApp, DesktopServer
    from jarvis.repo import close_all
    from test_repo_index import make_repo

    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "home"))
    server = FakeServer()
    monkeypatch.setattr(imagegen, "status", lambda: {"available": True})
    monkeypatch.setattr(imagegen, "get_server", lambda config=None: server)
    provider = ScriptedProvider([
        tool_turn("generate_image", {"prompt": "a shop sign", "path": "img/sign.png"}),
        text_turn("Saved img/sign.png."),
    ])
    app = DesktopApp(provider_factory=lambda config, console: provider,
                     config_overrides={"permission_mode": "yolo", "memory_enabled": False}, watch_interval=0.2)
    srv = DesktopServer(app)
    srv.start()
    try:
        from test_desktop_server import Client
        c = Client(app, srv)
        root = make_repo(tmp_path / "shop")
        assert c.post("/api/project/open", {"path": str(root)})["ok"]
        c.wait(lambda: c.get("/api/status")["agent"] == "ready", what="agent")
        mark = c.prompt("generate an image of a shop sign")

        results = [d for _, k, d in c.events({"tool_result"}, mark) if d["name"] == "generate_image"]
        assert results and results[0]["image"]["path"] == "img/sign.png"
        assert c.events({"tool_progress"}, mark)
        end = c.events({"turn_end"}, mark)[-1][2]
        assert end["timings"]["tools"]["generate_image"]["count"] == 1

        status, body, headers = c.call("/api/image?path=img/sign.png")
        assert status == 200 and body.startswith(b"\x89PNG") and headers["Content-Type"] == "image/png"
        assert c.call("/api/image?path=img/sign.png", token=False)[0] == 401
        assert c.call("/api/image?path=shop/models.py")[0] == 415          # images only
        assert c.call("/api/image?path=../outside.png")[0] == 400          # confined to the project
        assert c.call("/api/image?path=img/none.png")[0] in (400, 404)      # path check refuses missing files
        assert c.call("/api/open-image", {"path": "shop/models.py"})[0] == 404
    finally:
        srv.stop()
        close_all()


# -- the real thing -----------------------------------------------------------------------------


@pytest.mark.skipif(not imagegen.status()["available"], reason="ml/imagegen runtime or model not installed")
def test_real_local_generation(tmp_path):
    """One real 256x256, 8-step image on the installed model."""
    server = imagegen.ImageServer(imagegen.pick_model(), idle_unload_s=0,
                                  work_dir=tmp_path, log_path=tmp_path / "server.log")
    try:
        labels = []
        out = server.generate(imagegen.GenRequest(prompt="a red apple on a wooden table, photo",
                                                  negative_prompt=imagegen.DEFAULT_NEGATIVE,
                                                  width=256, height=256, steps=8, seed=42),
                              progress=lambda label, frac: labels.append(label))
        assert out.png.startswith(b"\x89PNG") and (out.width, out.height) == (256, 256)
        assert out.seed == 42 and any("sampling" in l for l in labels)
        from PIL import Image
        import io
        img = Image.open(io.BytesIO(out.png)).convert("RGB")
        px = list(img.getdata())
        assert len(set(px)) > 1000          # a real picture, not a flat fill
    finally:
        server.stop()
    assert not server.running()
