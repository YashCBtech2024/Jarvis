"""The whole-computer map: drives, lazy folders, the index of names, search, relations. Folders made here stand in for drives."""
from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

import pytest

from jarvis.desktop import sysmap as mod
from jarvis.desktop.sysmap import SystemMap
from test_agent_loop import ScriptedProvider
from test_desktop_server import make_client  # noqa: F401  (fixture)


def put(path: Path, text: str = "x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def drives(tmp_path):
    c, d = tmp_path / "C", tmp_path / "D"
    put(c / "Users" / "me" / "letter.txt")
    put(c / "Windows" / "notepad.exe")
    put(d / "shop" / "pyproject.toml", "")
    put(d / "shop" / "shop" / "__init__.py", "")
    put(d / "shop" / "shop" / "cart.py", "from . import tax\nfrom shop.money import rupees\nimport json\n")
    put(d / "shop" / "shop" / "tax.py", "RATE = 18\n")
    put(d / "shop" / "shop" / "money.py", "def rupees(x): return x\n")
    put(d / "shop" / "app.py", "import shop.cart\n# tax is only mentioned here\n")
    put(d / "shop" / "node_modules" / "left" / "pad.js")
    return c, d


@pytest.fixture
def sysmap(drives, tmp_path):
    m = SystemMap(tmp_path / "index.db", roots=[str(x) for x in drives])
    m.rest = 0
    yield m
    m.stop_index()


def index(m, *roots):
    assert m.start_index([str(r) for r in roots or m.roots()])["ok"]
    m._thread.join(60)
    assert not m.progress["running"] and not m.progress["error"], m.progress


def names(result):
    return [Path(h["path"]).name for h in result["hits"]]


def test_the_real_drives_of_this_computer_are_found():
    real = SystemMap(Path("unused.db")).drives()
    assert any(d["path"].upper().startswith(os.environ.get("SYSTEMDRIVE", "/")[:2].upper()) and d["total"] > 0 for d in real)


def test_folders_are_read_when_opened_and_in_pages(sysmap, drives):
    for i in range(130):
        put(drives[0] / "many" / f"f{i:03}.txt")
    page = sysmap.list(str(drives[0] / "many"))
    assert page["total"] == 130 and len(page["nodes"]) == 60
    rest = sysmap.list(str(drives[0] / "many"), offset=60, limit=200)
    assert len(rest["nodes"]) == 70 and not {n["path"] for n in rest["nodes"]} & {n["path"] for n in page["nodes"]}
    far = sysmap.list(str(drives[0] / "many"), include=str(drives[0] / "many" / "f129.txt"))
    assert far["nodes"][-1]["name"] == "f129.txt" and len(far["nodes"]) == 61
    assert not sysmap.db.exists()                                   # browsing needs no index


def test_folders_come_first_and_projects_are_marked(sysmap, drives):
    nodes = sysmap.list(str(drives[1]))["nodes"]
    assert nodes[0]["name"] == "shop" and nodes[0]["project"] == "Python project"
    assert [n["type"] for n in sysmap.list(str(drives[1] / "shop"))["nodes"]] == ["dir", "dir", "file", "file"]
    assert sysmap.info(str(drives[1] / "shop" / "shop" / "tax.py"))["project"]["path"] == str(drives[1] / "shop")


@pytest.mark.parametrize("bad", ["", "relative/path", "\\\\server\\share", "Z:\\nowhere", "C:\\..\\..\\x"])
def test_only_full_paths_on_the_shown_drives_are_answered(sysmap, bad):
    with pytest.raises(ValueError):
        sysmap.list(bad)


def test_leaving_a_drive_with_dots_is_refused(sysmap, drives):
    with pytest.raises(ValueError):
        sysmap.list(str(drives[0]) + "\\..\\..")


def test_a_protected_folder_is_shown_and_left_alone(sysmap, drives, monkeypatch):
    secret = put(drives[0] / "secret" / "inside.txt").parent
    real = os.scandir

    def scandir(path="."):
        if os.path.normcase(str(path)) == os.path.normcase(str(secret)):
            raise PermissionError(13, "Access is denied")
        return real(path)
    monkeypatch.setattr(mod.os, "scandir", scandir)
    node = next(n for n in sysmap.list(str(drives[0]))["nodes"] if n["name"] == "secret")
    assert node["protected"] and sysmap.list(str(secret))["protected"]
    index(sysmap)
    assert names(sysmap.search("inside.txt")) == [] and names(sysmap.search("letter")) == ["letter.txt"]
    assert sysmap.drives()[0]["index"]["protected"] == 1


def test_search_covers_every_indexed_drive(sysmap, drives):
    assert sysmap.search("cart")["needs_index"]
    index(sysmap)
    assert names(sysmap.search("notepad.exe")) == ["notepad.exe"] and names(sysmap.search("cart.py")) == ["cart.py"]
    assert names(sysmap.search("shop tax")) == ["tax.py"]                       # words of the path count too
    assert names(sysmap.search("letter", root=str(drives[1]))) == []
    assert names(sysmap.search("100%_x")) == []                                 # % and _ are plain characters
    assert sysmap.search("pad.js")["hits"] == []                                # node_modules is left out
    assert [h["type"] for h in sysmap.search("shop")["hits"]][:2] == ["dir", "dir"]


def test_a_second_run_reads_only_what_changed(sysmap, drives):
    index(sysmap)
    first = sysmap.progress["read"]
    index(sysmap)
    assert sysmap.progress["read"] == 0 and first > 0
    time.sleep(0.02)
    put(drives[1] / "shop" / "shop" / "coupon.py")
    (drives[0] / "Users" / "me" / "letter.txt").unlink()
    (drives[0] / "Users" / "me").rmdir()
    index(sysmap)
    assert names(sysmap.search("coupon")) == ["coupon.py"] and sysmap.search("letter")["hits"] == []
    assert sysmap.search("users")["hits"] and sysmap.drives()[0]["index"]["files"] == 1


def test_stopping_keeps_what_was_read_and_the_next_run_finishes(sysmap, drives, monkeypatch):
    monkeypatch.setattr(mod, "_WORK", -1)                      # a pause after every folder: not finished yet, however fast the computer is
    for i in range(300):
        put(drives[0] / "deep" / f"d{i}" / "note.txt")
    sysmap.rest = 0.2
    sysmap.start_index([str(drives[0])])
    time.sleep(0.3)
    sysmap.stop_index()
    assert sysmap.progress["stopped"] and sysmap.drives()[0]["index"]["finished"] is None
    sysmap.rest = 0
    index(sysmap, drives[0])
    assert sysmap.drives()[0]["index"]["finished"] and sysmap.drives()[0]["index"]["files"] == 302


def test_one_index_at_a_time_and_only_known_drives(sysmap, drives):
    assert not sysmap.start_index(["Q:\\"])["ok"]
    sysmap.rest = 0.5
    for i in range(400):
        put(drives[0] / "slow" / f"d{i}" / "n.txt")
    assert sysmap.start_index([str(drives[0])])["ok"] and not sysmap.start_index([str(drives[1])])["ok"]


def test_a_large_tree_is_indexed_and_searched_quickly(sysmap, drives):
    for d in range(60):
        folder = drives[0] / "big" / f"d{d}"
        folder.mkdir(parents=True)
        for f in range(50):
            (folder / f"part-{d}-{f}.dat").touch()
    index(sysmap)
    r = sysmap.search("part-59-49")
    assert names(r) == ["part-59-49.dat"] and r["ms"] < 500
    assert sysmap.search("part")["more"] and len(sysmap.search("part")["hits"]) == 100


@pytest.mark.skipif(os.name != "nt", reason="junctions are a Windows thing")
def test_a_junction_is_shown_but_not_followed(sysmap, drives):
    loop = drives[0] / "Users" / "again"
    done = subprocess.run(["cmd", "/c", "mklink", "/J", str(loop), str(drives[0])], capture_output=True)
    if done.returncode:
        pytest.skip("junctions cannot be made here")
    node = next(n for n in sysmap.list(str(drives[0] / "Users"))["nodes"] if n["name"] == "again")
    assert node["type"] == "link" and Path(node["target"]) == drives[0]
    index(sysmap)
    assert names(sysmap.search("letter")) == ["letter.txt"]
    os.rmdir(loop)


def test_open_folders_that_changed_are_named(sysmap, drives):
    paths = [str(drives[0] / "Users" / "me"), str(drives[1] / "shop")]
    seen = {p: sysmap.list(p)["mtime"] for p in paths}
    assert sysmap.changed(seen) == []
    time.sleep(0.02)
    put(drives[1] / "shop" / "new.txt")
    assert sysmap.changed(seen) == [paths[1]]


def test_relations_come_from_the_source(sysmap, drives):
    shop = drives[1] / "shop" / "shop"
    r = sysmap.relations(str(shop / "cart.py"))
    assert {Path(p).name for p in r["uses"]} == {"tax.py", "money.py"} and r["outside"] == ["json"]
    assert [Path(p).name for p in r["used_by"]] == ["app.py"]
    tax = sysmap.relations(str(shop / "tax.py"))
    assert [Path(p).name for p in tax["used_by"]] == ["cart.py"]                # a mention in a comment is no import


def test_relations_of_javascript_and_c(sysmap, drives):
    web = drives[1] / "web"
    put(web / "package.json", "{}")
    put(web / "main.js", 'import { a } from "./lib/a.js";\nconst b = require("./b");\nimport React from "react";\n')
    put(web / "lib" / "a.js"), put(web / "b.ts"), put(web / "m.c", '#include "m.h"\n#include <stdio.h>\n'), put(web / "m.h")
    r = sysmap.relations(str(web / "main.js"))
    assert {Path(p).name for p in r["uses"]} == {"a.js", "b.ts"} and r["outside"] == ["react"]
    assert [Path(p).name for p in sysmap.relations(str(web / "m.h"))["used_by"]] == ["m.c"]


def test_recent_files_come_from_the_index(sysmap, drives):
    old = put(drives[0] / "old.txt")
    os.utime(old, (time.time() - 90 * 86400,) * 2)
    index(sysmap)
    found = [f["name"] for f in sysmap.recent()["files"]]
    assert "letter.txt" in found and "old.txt" not in found


def test_nothing_on_the_drives_is_changed(sysmap, drives):
    def state():
        return {str(p): (p.stat().st_size, p.stat().st_mtime_ns) for d in drives for p in d.rglob("*")}
    before = state()
    index(sysmap)
    sysmap.search("shop"), sysmap.recent(), sysmap.list(str(drives[1])), sysmap.relations(str(drives[1] / "shop" / "app.py"))
    assert sysmap.forget()["ok"] and not sysmap.db.exists() and state() == before


def test_the_window_gets_it_over_http_and_cannot_write_with_it(make_client, drives, tmp_path):
    c = make_client(ScriptedProvider([]))
    c.app.sysmap = SystemMap(tmp_path / "i.db", c.app.bus.publish, roots=[str(x) for x in drives])
    from urllib.parse import quote
    assert [d["path"] for d in c.get("/api/sys/drives")["drives"]] == [str(x) for x in drives]
    assert c.get(f"/api/sys/list?path={quote(str(drives[1]))}")["nodes"][0]["name"] == "shop"
    assert c.call("/api/sys/list?path=relative")[0] == 400
    assert c.post("/api/sys/index", {"drives": [str(drives[0])]})["ok"]
    c.wait(lambda: not c.get("/api/sys/status")["running"], what="the index")
    assert c.get("/api/sys/search?q=letter")["hits"][0]["name"] == "letter.txt"
    assert c.events({"sysmap"})[-1][2]["running"] is False
    for what in ("delete", "move", "write", "rename"):
        assert c.call(f"/api/sys/{what}", {"path": str(drives[0] / "Users")})[0] == 404
    assert (drives[0] / "Users" / "me" / "letter.txt").exists()
