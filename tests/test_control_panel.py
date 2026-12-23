"""The desktop window's view of computer control: its API, and who may read the pictures."""
from __future__ import annotations

import os

import pytest

from jarvis.control import session as ses, win32
from test_agent_loop import ScriptedProvider
from test_desktop_server import make_client  # noqa: F401 - fixture

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows only")


def test_the_panel_reads_actions_and_pictures(make_client, tmp_path):  # noqa: F811
    c = make_client(ScriptedProvider([]))
    assert c.get("/api/control") == {"ok": True, "actions": [], "workflows": []}
    s = ses.for_agent(c.app.host.agent)
    s._store(ses.Record(1, "2026-12-19 05:00:00", "", "press Save", "x", "", "executed", ses.VERIFIED))
    s.workflows.append({"goal": "g", "total": 2, "done": 1, "problem": "p", "time": "t", "result": "failed"})
    got = c.get("/api/control")
    assert got["actions"][0]["verification"] == "verified" and got["workflows"][0]["result"] == "failed"
    shots = s.home / "shots"
    shots.mkdir(parents=True)
    (shots / "shot-050000-1.png").write_bytes(win32.png_encode(bytes(16), 2, 2))
    (s.home / "secret.png").write_bytes(b"x")
    assert c.call("/api/control/shot?name=shot-050000-1.png")[0] == 200
    assert c.call("/api/control/shot?name=shot-050000-1.png", token=False)[0] == 401
    for bad in ("..%2Fsecret.png", "..%5Csecret.png", "secret.png", "", "shot-050000-9.png"):
        assert c.call(f"/api/control/shot?name={bad}")[0] in (400, 404), bad
