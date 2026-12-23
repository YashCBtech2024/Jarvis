"""Desktop project services: change tracking, the watcher, the project map and
reference repair after a move.

Each test builds the sample shop project in a temporary folder, with
JARVIS_HOME pointed at a temporary folder too; no model is started.
"""

from __future__ import annotations

import time

import pytest

from jarvis.desktop import projectmap
from jarvis.desktop import tree as treemod
from jarvis.desktop.changes import ChangeTracker
from jarvis.desktop.host import ProjectHost
from jarvis.desktop.watcher import Watcher
from jarvis.repo import RepoQuery, close_all
from test_repo_index import make_repo


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "home"))
    return tmp_path / "home"


@pytest.fixture
def shop(tmp_path, home):
    return make_repo(tmp_path / "shop-project")


@pytest.fixture
def host(shop):
    events = []
    h = ProjectHost(shop, lambda kind, **data: events.append((kind, data)) or len(events), watch=False)
    h.events = events
    h.start(connect=False)
    yield h
    h.close()
    close_all()


# -- change tracking ---------------------------------------------------------------


def test_task_records_created_modified_deleted_and_diffs(shop, tmp_path):
    t = ChangeTracker(shop, tmp_path / "store")
    tid = t.begin_task("edit things")
    t.before_tool("edit_file", {"path": "shop/pricing.py"})
    t.before_tool("delete_path", {"path": "README.md"})
    (shop / "shop" / "pricing.py").write_text("TAX_RATE = 0.25\n", encoding="utf-8")
    (shop / "shop" / "coupons.py").write_text("def redeem(c):\n    return 0\n", encoding="utf-8")
    (shop / "README.md").unlink()
    rec = t.end_task("completed", "done")
    kinds = {c["path"]: c["kind"] for c in rec["changes"]}
    assert rec["id"] == tid and rec["source"] == "jarvis"
    assert kinds == {"shop/pricing.py": "modified", "shop/coupons.py": "created", "README.md": "deleted"}
    d = t.diff(tid, "shop/pricing.py")
    assert d["ok"] and "-TAX_RATE = 0.2" in d["diff"] and "+TAX_RATE = 0.25" in d["diff"]
    assert "captured before" in d["note"]
    assert "-# Shop" in t.diff(tid, "README.md")["diff"]
    assert "+def redeem" in t.diff(tid, "shop/coupons.py")["diff"]
    st = t.statuses()
    assert st["shop/coupons.py"]["status"] == "created" and st["README.md"]["status"] == "deleted"
    assert t.diff(tid, "main.py")["ok"] is False


def test_move_tool_is_recorded_as_rename(shop, tmp_path):
    t = ChangeTracker(shop, tmp_path / "store")
    tid = t.begin_task("move it")
    args = {"source": "shop/pricing.py", "destination": "shop/money.py"}
    t.before_tool("move_path", args)
    (shop / "shop" / "pricing.py").rename(shop / "shop" / "money.py")
    t.after_tool("move_path", type("R", (), {"ok": True})())
    rec = t.end_task("completed")
    assert rec["changes"] == [{"path": "shop/money.py", "old_path": "shop/pricing.py", "kind": "renamed",
                               "before": rec["changes"][0]["before"], "after": rec["changes"][0]["after"]}]
    st = t.statuses([tid])
    assert st["shop/pricing.py"]["moved_to"] == "shop/money.py"


def test_unchanged_touch_is_not_a_change(shop, tmp_path):
    t = ChangeTracker(shop, tmp_path / "store")
    t.begin_task("noop")
    t.before_tool("write_file", {"path": "main.py"})
    p = shop / "main.py"
    p.write_bytes(p.read_bytes())
    time.sleep(0.01)
    assert t.end_task("completed")["changes"] == []


def test_history_skips_a_torn_line(shop, tmp_path):
    t = ChangeTracker(shop, tmp_path / "store")
    t.record_external(["a.py"], [], [], [])
    with open(t.history_path, "a", encoding="utf-8") as fh:
        fh.write('{"id": "broken')
    assert [r["source"] for r in t.history()] == ["external"]


# -- tree and watcher ---------------------------------------------------------------------


def test_tree_marks_ignored_folders_and_skips_their_files(shop):
    tree = treemod.walk(shop)
    nodes = {n["path"]: n for n in tree.as_nodes()}
    assert "shop/auth.py" in nodes and nodes["shop"]["type"] == "dir"
    assert nodes["build"].get("ignored") and "build/gen.py" not in nodes
    assert nodes["venv"].get("ignored")
    assert "debug.log" not in nodes


def test_watcher_reports_settled_changes_and_renames(shop):
    seen = []
    w = Watcher(shop, seen.append, interval=0.01)
    w.resync()
    (shop / "shop" / "pricing.py").rename(shop / "shop" / "prices.py")
    (shop / "notes.txt").write_text("n\n", encoding="utf-8")
    w.poll_once()
    assert not seen, "a change is reported only after two walks agree"
    w.poll_once()
    assert len(seen) == 1
    ch = seen[0]
    assert ch["renamed"] == [("shop/pricing.py", "shop/prices.py")]
    assert ch["added"] == ["notes.txt"] and ch["deleted"] == []
    w.poll_once()
    assert len(seen) == 1


def test_host_records_external_edits_but_not_its_own(host, shop):
    host.watcher = Watcher(shop, host._on_external_change, interval=0.01)
    host.watcher.resync()
    host.file_op("mkdir", {"parent": "", "name": "docs"})
    (shop / "shop" / "pricing.py").write_text("TAX_RATE = 0.3\n", encoding="utf-8")
    host.watcher.poll_once()
    host.watcher.poll_once()
    ext = [r for r in host.tracker.history() if r["source"] == "external"]
    assert len(ext) == 1
    assert ext[0]["changes"] == [{"path": "shop/pricing.py", "kind": "modified"}]
    assert any(k == "fs_changed" for k, _ in host.events)


# -- project map ----------------------------------------------------------------------------


def test_project_graph_nodes_edges_and_tags(host):
    g = host.project_graph()
    nodes = {n["path"]: n for n in g["nodes"]}
    assert nodes["main.py"]["tag"] == "entry"
    assert nodes["tests/test_auth.py"]["tag"] == "test"
    assert nodes["shop/__init__.py"]["tag"] == "package"
    assert nodes["config.json"]["tag"] == "config"
    assert nodes["shop/auth.py"]["tag"] == "module" and nodes["shop/auth.py"]["lines"] > 10
    assert ".env" not in nodes, "secret-looking files are not indexed"
    imports = {(e["from"], e["to"]): e for e in g["edges"] if e["kind"] == "imports"}
    assert imports[("shop/api.py", "shop/auth.py")]["status"] == "internal-verified"
    assert "authenticate" in imports[("shop/api.py", "shop/auth.py")]["symbols"]
    assert ("main.py", "shop/api.py") in imports
    assert all(e["from"] != e["to"] for e in g["edges"])
    assert g["missing"] == []


def test_project_graph_lists_missing_imports_without_edges(host, shop):
    (shop / "shop" / "broken.py").write_text("from shop.nothing_here import x\n", encoding="utf-8")
    g = host.project_graph()
    assert [m["path"] for m in g["missing"]] == ["shop/broken.py"]
    assert not any(e["from"] == "shop/broken.py" for e in g["edges"])


def test_dependency_graph_roles(host):
    g = host.dependency_graph("shop/auth.py")
    roles = {n["path"]: n["role"] for n in g["nodes"]}
    assert roles["shop/auth.py"] == "center"
    assert roles["shop/models.py"] == "imports" and roles["shop/storage.py"] == "imports"
    assert roles["shop/api.py"] == "imported_by"
    assert roles["tests/test_auth.py"] == "test"
    assert roles["main.py"] == "affected"
    assert [t["path"] for t in g["tests"]] == ["tests/test_auth.py"]


def test_impact_of_a_move_lists_broken_imports(host, shop):
    host.fileops.move(["shop/cart.py"], "")         # api.py's `from shop.cart import Cart` breaks
    q = RepoQuery(host.index)
    imp = projectmap.impact_of_changes(q, [{"path": "cart.py", "old_path": "shop/cart.py", "kind": "renamed"}])
    assert [(b["path"], b["reason"]) for b in imp["broken"]] == [
        ("shop/api.py", "imports a module that was moved or deleted")]
    assert "cart.py" not in imp["affected"]


# -- reference repair -------------------------------------------------------------------------


def _source(shop, rel):
    return (shop / rel).read_text(encoding="utf-8")


def test_move_proposes_fixes_and_changes_nothing_until_approved(host, shop):
    before = {p: _source(shop, p) for p in ("shop/api.py", "tests/test_auth.py")}
    host.file_op("mkdir", {"parent": "shop", "name": "security"})
    r = host.file_op("move", {"sources": ["shop/auth.py"], "dest": "shop/security"})
    assert r["ok"] and (shop / "shop" / "security" / "auth.py").exists()
    plan = r["repair"]
    paths = {e["path"] for e in plan["edits"]}
    assert {"shop/api.py", "tests/test_auth.py", "shop/security/auth.py"} <= paths
    assert plan["tests"] == ["tests/test_auth.py"]
    # Previewing rewrote nothing.
    assert {p: _source(shop, p) for p in before} == before
    assert any(u["path"] == "shop/api.py" for u in host.repair.unresolved_now())


def test_apply_selected_fixes_checks_imports_and_records(host, shop):
    host.file_op("mkdir", {"parent": "shop", "name": "security"})
    plan = host.file_op("move", {"sources": ["shop/auth.py"], "dest": "shop/security"})["repair"]
    res = host.apply_repair(plan["id"], None, run_tests=False)
    assert res["ok"] and not res["skipped"]
    assert len(res["applied"]) == len(plan["edits"])
    assert "from shop.security.auth import authenticate as do_auth" in _source(shop, "shop/api.py")
    assert "import shop.security.auth as a" in _source(shop, "tests/test_auth.py")
    assert "from ..models import User" in _source(shop, "shop/security/auth.py")
    assert res["unresolved"] == []
    assert res["checks"]["imports"] and all(c["ok"] for c in res["checks"]["imports"])
    rec = host.tracker.get(res["record"])
    assert rec["source"] == "user" and {c["path"] for c in rec["changes"]} == set(res["backups"])
    # Undo the fixes: files return to their pre-fix content.
    undo = host.undo_repair(res["backups"])
    assert undo["ok"] and sorted(undo["restored"]) == sorted(res["backups"])
    assert "from shop.auth import authenticate as do_auth" in _source(shop, "shop/api.py")


def test_apply_runs_related_tests(host):
    host.file_op("mkdir", {"parent": "shop", "name": "security"})
    plan = host.file_op("move", {"sources": ["shop/auth.py"], "dest": "shop/security"})["repair"]
    res = host.apply_repair(plan["id"], None, run_tests=True)
    tests = res["checks"]["tests"]
    if not tests.get("ran"):
        pytest.skip(f"tests not run: {tests.get('reason')}")
    assert tests["ok"], tests["output"]
    assert "2 passed" in tests["output"]


def test_only_chosen_edits_are_applied(host, shop):
    host.file_op("mkdir", {"parent": "shop", "name": "security"})
    plan = host.file_op("move", {"sources": ["shop/auth.py"], "dest": "shop/security"})["repair"]
    one = next(e for e in plan["edits"] if e["path"] == "shop/api.py")
    res = host.apply_repair(plan["id"], [one["id"]], run_tests=False)
    assert res["applied"] == [one["id"]]
    assert "shop.auth" in _source(shop, "tests/test_auth.py")
    assert any(u["path"] == "tests/test_auth.py" for u in res["unresolved"])


def test_edit_is_skipped_when_the_file_changed_after_the_preview(host, shop):
    host.file_op("mkdir", {"parent": "shop", "name": "security"})
    plan = host.file_op("move", {"sources": ["shop/auth.py"], "dest": "shop/security"})["repair"]
    api = shop / "shop" / "api.py"
    api.write_text(_source(shop, "shop/api.py").replace("from shop.auth import authenticate as do_auth",
                                                        "from shop.auth import authenticate as login"),
                   encoding="utf-8")
    res = host.apply_repair(plan["id"], None, run_tests=False)
    assert any(s["path"] == "shop/api.py" and "changed since the preview" in s["reason"] for s in res["skipped"])
    assert "authenticate as login" in _source(shop, "shop/api.py")


def test_crlf_files_keep_their_line_endings(host, shop):
    for rel in ("shop/api.py", "tests/test_auth.py"):
        p = shop / rel
        p.write_bytes(p.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))
    host.index.update()
    host.file_op("mkdir", {"parent": "shop", "name": "security"})
    plan = host.file_op("move", {"sources": ["shop/auth.py"], "dest": "shop/security"})["repair"]
    res = host.apply_repair(plan["id"], None, run_tests=False)
    assert not res["skipped"]
    raw = (shop / "shop" / "api.py").read_bytes()
    assert b"from shop.security.auth import" in raw
    assert raw.count(b"\r\n") == raw.count(b"\n"), "every line ending stays CRLF"


def test_undo_repair_rejects_paths_outside_the_project(host):
    from jarvis.desktop.fsops import FileOpError
    with pytest.raises(FileOpError):
        host.undo_repair({"../outside.py": "0" * 40})


def test_repair_preview_can_be_turned_off(shop, home):
    h = ProjectHost(shop, lambda *a, **k: 0, watch=False, config_overrides={"desktop_repair_preview": False})
    h.start(connect=False)
    try:
        r = h.file_op("move", {"sources": ["shop/pricing.py"], "dest": ""})
        assert r["ok"] and "repair" not in r
    finally:
        h.close()
        close_all()


def test_terminal_runs_commands_in_the_project_and_streams_output(shop):
    import sys
    from jarvis.desktop.terminal import Terminal
    events = []
    term = Terminal(shop, "powershell" if sys.platform == "win32" else "bash",
                    lambda kind, **d: events.append((kind, d)) or len(events))
    job = term.run("Get-ChildItem -Name main.py" if sys.platform == "win32" else "ls main.py")
    end = time.time() + 30
    while time.time() < end and not any(k == "term_end" for k, _ in events):
        time.sleep(0.05)
    out = "".join(d.get("text", "") for k, d in events if k == "term_output")
    assert "main.py" in out
    assert [d.get("exit") for k, d in events if k == "term_end"] == [0]
    assert job.id


def test_terminal_jarvis_command_uses_this_installation(shop, monkeypatch):
    import sys
    from jarvis.desktop.terminal import Terminal
    term = Terminal(shop, "powershell", lambda *a, **k: 0)
    argv = " ".join(term._argv("jarvis --sessions"))
    assert "run_jarvis.py" in argv and sys.executable in argv and "--sessions" in argv
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    argv = " ".join(term._argv("jarvis --doctor"))
    assert "run_jarvis.py" not in argv and f'& "{sys.executable}" --doctor' in argv


def test_without_a_model_the_host_says_so_and_refuses_prompts(host):
    st = host.status()
    assert st["agent"] == "off" and "not started" in st["agent_error"]
    r = host.submit("hello")
    assert r["ok"] is False and "not ready" in r["error"]
    assert host.tree()["nodes"], "files still work without a model"


def test_file_ops_wait_while_jarvis_works(host):
    host.busy = True
    try:
        r = host.file_op("mkdir", {"parent": "", "name": "x"})
        assert r == {"ok": False, "code": "busy",
                     "error": "Jarvis is working on this project; file operations wait until it finishes"}
    finally:
        host.busy = False
