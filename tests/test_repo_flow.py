"""Following calls through objects, threads, callbacks, HTTP addresses and events. A small project with every kind of link, and Jarvis itself."""
from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from jarvis.repo import RepoQuery, fresh_index
from jarvis.repo import flow

FILES = {
    "shop/__init__.py": "",
    "shop/server.py": '''
        from .desk import Desk
        from .bus import Bus

        class App:
            def __init__(self):
                self.bus = Bus()
                self.desk = Desk(self.bus.publish)

        def make_handler(app: App):
            class Handler:
                def do_POST(self, path):
                    if path == "/api/order":
                        return app.desk.take(path)
                    if path == "/api/ping":
                        return pong()
            return Handler

        def pong():
            return "pong"
        ''',
    "shop/bus.py": '''
        class Bus:
            def publish(self, kind, **data):
                self.store(kind)
            def store(self, kind):
                pass
        ''',
    "shop/desk.py": '''
        import threading
        from .pay import build

        class Desk:
            def __init__(self, publish):
                self.publish = publish
                self.payment = build("card")

            def take(self, order):
                threading.Thread(target=self._work, args=(order,)).start()

            def _work(self, order):
                self.payment.charge(order)
                self.publish("done", order=order)
                order.frobnicate()
        ''',
    "shop/pay.py": '''
        class Payment:
            def charge(self, order):
                raise NotImplementedError

        class Card(Payment):
            def charge(self, order):
                return check(order)

        class Cash(Payment):
            def charge(self, order):
                return order

        def build(kind) -> Payment:
            return Card() if kind == "card" else Cash()

        def check(order):
            return order
        ''',
    "web/app.js": '''
        import { api } from "./core.js";
        function send(text) {
          api("/api/order", { text });
        }
        function onEvent(ev) {
          switch (ev.type) {
            case "done": return finished(ev);
          }
        }
        function finished(ev) { console.log("pong(", ev); }
        ''',
    "web/core.js": "export async function api(path, body) {\n  return fetch(path, body);\n}\n",
    "other/unrelated.py": "def charge(x):\n    return x\n",
}


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "home"))
    root = tmp_path / "project"
    for name, text in FILES.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(text).lstrip("\n"), encoding="utf-8")
    return root


def query(root):
    return RepoQuery(fresh_index(root)[0])


def links(f, qual):
    key = next(k for k in f.nodes if k[1] == qual)
    return {(e.how, e.target[1], e.sure) for e in f.edges(key)}


def test_objects_threads_callbacks_addresses_and_events_are_followed(project):
    f = flow.flow_for(query(project))
    assert ("HTTP", "make_handler.Handler.do_POST [/api/order]", "verified") in links(f, "send")
    assert links(f, "make_handler.Handler.do_POST [/api/order]") == {("calls", "Desk.take", "verified")}     # not the other address
    assert ("starts in a thread", "Desk._work", "verified") in links(f, "Desk.take")
    work = links(f, "Desk._work")
    assert ("calls", "Bus.publish", "inferred") in work                                  # handed to the constructor
    assert ("event", "on 'done'", "inferred") in work
    assert {t for h, t, _ in work if t.endswith("charge")} == {"Card.charge", "Cash.charge"}                 # not the bare base, not other/
    assert links(f, "on 'done'") == {("calls", "finished", "verified")}
    assert links(f, "finished") == set()                                                 # a name inside a string is no call


def test_a_call_that_cannot_be_followed_is_named_not_guessed(project):
    (project / "shop" / "odd.py").write_text("class A:\n    def frobnicate(self): pass\n" + "".join(
        f"class B{i}:\n    def frobnicate(self): pass\n" for i in range(5)))
    f = flow.flow_for(query(project))
    key = ("shop/desk.py", "Desk._work")
    assert [name for _, name in f.unknown(key)] == ["order.frobnicate"]
    assert not any("frobnicate" in e.target[1] for e in f.edges(key))


def test_a_request_is_traced_through_the_named_parts(project):
    text = flow.trace(query(project), "app.js:send", ["server", "desk", "pay", "UI"], diagram=True)
    assert "web/app.js:3 send HTTP -> shop/server.py:12" in text and 'api("/api/order"' in text
    assert "starts in a thread -> shop/desk.py:12 Desk._work [verified]" in text
    assert "one of 2 implementations: Card, Cash" in text
    assert "UI: already reached" in text
    assert "sequenceDiagram" in text and text.count("->>") + text.count("-->>") >= 4


def test_the_diagram_shows_exactly_the_steps(project):
    text = flow.trace(query(project), "/api/order", ["payment"], diagram=True)
    steps = [ln for ln in text.splitlines() if ln[:1].isdigit() and ". " in ln[:4]]
    arrows = [ln for ln in text.splitlines() if ">>" in ln]
    assert len(steps) == len(arrows) == 3 and arrows[-1].strip().startswith("P") and "-->>" in arrows[-1]


def test_parts_that_do_not_exist_are_reported(project):
    text = flow.trace(query(project), "send", ["server", "database", "unrelated"])
    assert "'database': no file, class or function with that name" in text
    assert "unrelated: no way to it was found" in text
    assert "No function, file or address 'nothing_here' was found" in flow.trace(query(project), "nothing_here")


def test_a_start_can_be_a_line_a_method_or_an_address(project):
    f = flow.flow_for(query(project))
    assert f.find("shop/desk.py:15") == [("shop/desk.py", "Desk._work")] == f.find("Desk._work") == f.find("desk.py:_work")
    assert f.find("POST /api/ping")[0][1].endswith("[/api/ping]")


def test_an_edited_file_is_read_again(project):
    assert "Desk.take" in flow.trace(query(project), "/api/order", depth=1)
    server = project / "shop" / "server.py"
    server.write_text(server.read_text().replace("app.desk.take(path)", "pong()"))
    text = flow.trace(query(project), "/api/order", depth=1)
    assert "Desk.take" not in text and "pong" in text


def test_a_second_checkout_inside_the_project_is_not_read(project):
    copy = project / ".claude" / "worktrees" / "try"
    (copy / "shop").mkdir(parents=True)
    (copy / ".git").write_text("gitdir: C:/somewhere/.git/worktrees/try\n")
    (copy / "shop" / "desk.py").write_text("class Desk:\n    pass\n")
    nested = project / "vendor" / "lib"
    nested.mkdir(parents=True)
    (nested / ".git").write_text("gitdir: ../../.git/modules/lib\n")
    (nested / "lib.py").write_text("x = 1\n")
    paths = {r[0] for r in query(project).db.execute("SELECT path FROM files")}
    assert "vendor/lib/lib.py" in paths and not any("worktrees" in p for p in paths)


def test_a_handler_of_many_addresses_asks_which_one_and_window_means_the_page(project):
    """The model started at the handler itself and got the way of another address; 'window' found a function of that name."""
    text = flow.trace(query(project), "shop/server.py:do_POST", ["desk", "pay"])
    assert "/api/order" in text and "/api/ping" in text and "verified" not in text
    (project / "shop" / "glass.py").write_text("def window():\n    pass\n")
    f = flow.flow_for(query(project))
    assert {k[0].rsplit(".", 1)[1] for k in f.matching("window")} == {"js"}


@pytest.mark.parametrize("text, wanted", [
    ("Trace what happens when a user sends a prompt in the desktop app: from the server through the agent and the provider back to the window", True),
    ("How does a request get from the UI to the database handler?", True),
    ("Show the execution path of the login endpoint and draw a sequence diagram", True),
    ("What happens when water boils at high altitude?", False),
    ("Add a delete function to expense_tracker.py", False),
    ("Follow the recipe and write the steps to a file", False),
])
def test_questions_about_a_path_through_the_code_are_recognised(text, wanted):
    assert bool(flow.note_for(text, 50)) is wanted and not flow.note_for(text, 1)


def test_jarvis_itself_from_the_window_to_the_model_and_back(tmp_path, monkeypatch):
    """The question that took 23 partial reads of one file: a desktop request through server, agent, provider, tools, window."""
    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "home"))
    root = Path(__file__).resolve().parents[1]
    text = flow.trace(query(root), "app.js:send", ["server", "agent", "provider", "tool registry", "UI"])
    order = ["send HTTP -> jarvis/desktop/server.py", "ProjectHost.submit", "starts in a thread", "Agent.run_turn",
             "Provider.stream", "ToolRegistry."]
    at = [text.find(x) for x in order]
    assert -1 not in at and at == sorted(at), text
    for line in text.splitlines():                       # every place named exists and holds that code
        if line[:1].isdigit() and " -> " in line:
            path, rest = line.split(". ", 1)[1].split(":", 1)
            source = (root / path).read_text(encoding="utf-8").splitlines()
            assert int(rest.split()[0]) <= len(source)
            where, name = line.split(" -> ")[1].split(" [")[0].rsplit(" ", 1) if "[/" not in line.split(" -> ")[1] else (None, None)
            if where and not name.startswith(("on", "'")):
                p, n = where.rsplit(":", 1)
                assert name.split(".")[-1] in (root / p).read_text(encoding="utf-8").splitlines()[int(n) - 1]


def test_the_hint_names_the_parts_of_the_question_in_their_order():
    """The model left "provider" out of its call and traced side branches four more times to find it."""
    note = flow.note_for("Trace what happens when a user sends a prompt in the desktop app: from the server through the agent, the provider "
                         "and the tool registry back to the window", 50)
    assert 'through = ["server", "agent", "provider", "tool registry", "window"]' in note


def test_of_several_implementations_the_usual_one_is_followed(tmp_path):
    (tmp_path / "backends.py").write_text(
        "class Base:\n    def stream(self):\n        raise NotImplementedError\n\n"
        "class Another(Base):\n    def stream(self):\n        return another_work()\n\n"
        "class Local(Base):\n    def stream(self):\n        return local_work()\n\n"
        "def another_work():\n    pass\n\ndef local_work():\n    pass\n\n"
        "def build(kind) -> Base:\n    if kind == 'local':\n        return Local()\n    return Another()\n", encoding="utf-8")
    (tmp_path / "main.py").write_text("from backends import Base\n\ndef run(b: Base):\n    b.stream()\n", encoding="utf-8")
    text = flow.trace(query(tmp_path), "run", diagram=True)
    assert "Local.stream" in text and "one of 2 implementations: Another, Local" in text and "one of several" in text
