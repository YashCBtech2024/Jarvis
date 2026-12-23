"""Computer control on the REAL desktop: moves the mouse, types, opens and closes windows.

Skipped unless JARVIS_DESKTOP_TESTS=1, so an ordinary test run never takes the mouse from the person at the computer.
Only windows opened by these tests are used.
"""
from __future__ import annotations

import os
import subprocess
import threading
import time
import types

import pytest

from jarvis.control import session as ses, uia, win32
from jarvis.tools.base import ToolContext
from jarvis.tools.control_tools import BY_NAME

pytestmark = pytest.mark.skipif(os.name != "nt" or os.environ.get("JARVIS_DESKTOP_TESTS") != "1",
                                reason="uses the real mouse and keyboard; set JARVIS_DESKTOP_TESTS=1")

TITLE = "Control Test Bench"
FORM = r"""
Add-Type -AssemblyName System.Windows.Forms, System.Drawing
$f = New-Object Windows.Forms.Form; $f.Text = 'Control Test Bench'; $f.Width = 760; $f.Height = 640; $f.StartPosition = 'CenterScreen'
$script:n = 0
function Add($type, $text, $x, $y, $w = 160, $h = 30) { $c = New-Object "Windows.Forms.$type"; $c.Text = $text; $c.SetBounds($x, $y, $w, $h); $f.Controls.Add($c); $c }
$label = Add Label 'Count: 0' 20 20
$b = Add Button 'Count up' 20 60; $b.Add_Click({ $script:n++; $label.Text = "Count: $script:n" })
$d = Add Button 'Delete everything' 200 60; $d.Add_Click({ $label.Text = 'DELETED' })
$x = Add Button 'Does nothing' 380 60
$g = Add Button 'Not available' 560 60; $g.Enabled = $false
$t = Add TextBox '' 20 110 300; $t.AccessibleName = 'Name field'
$p = Add TextBox '' 20 150 300; $p.AccessibleName = 'Password field'; $p.UseSystemPasswordChar = $true
$c = Add CheckBox 'Option A' 20 190
$a = Add Button 'Ask me' 200 190; $a.Add_Click({ if ([Windows.Forms.MessageBox]::Show($f, 'The file already exists. Overwrite it?', 'Overwrite file', 'OKCancel') -eq 'OK') { $label.Text = 'OVERWRITTEN' } })
$s = Add Button 'Slow' 380 190; $s.Add_Click({ $k = New-Object Windows.Forms.Timer; $k.Interval = 1500; $k.Add_Tick({ $label.Text = 'Slow done'; $this.Stop() }); $k.Start() })
$l = Add ListBox '' 20 240 300 300; 1..100 | % { [void]$l.Items.Add("Item $_") }
[void]$f.ShowDialog()
"""


@pytest.fixture
def bench(tmp_path):
    proc = subprocess.Popen(["powershell.exe", "-NoProfile", "-STA", "-Command", FORM], creationflags=0x08000000,
                            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    asked: list[str] = []
    b = types.SimpleNamespace(asked=asked, answer="yes", proc=proc)
    try:
        end = time.monotonic() + 20
        while True:
            mine = [w for w in win32.windows() if w.title == TITLE and w.pid == proc.pid]
            if mine:
                break
            assert time.monotonic() < end, "the test window did not open"
            time.sleep(0.1)
        b.hwnd = mine[0].hwnd
        config = {"control_data_dir": str(tmp_path / "ctl"), "control_enabled": True, "control_max_actions": 40,
                  "provider": "local"}

        def ask(tool, args, risk, note=""):
            asked.append(note)
            return b.answer
        b.cancel = threading.Event()
        b.events = []
        console = types.SimpleNamespace(control=types.SimpleNamespace(cancel=b.cancel, paused=False, hold=lambda: None),
                                        emit=lambda kind, **d: b.events.append(d))
        agent = types.SimpleNamespace(config=config, console=console, provider=None,
                                      permissions=types.SimpleNamespace(mode="yolo", asker=ask))
        ctx = ToolContext(config=config, project_root=tmp_path, agent=agent)
        b.s = ses.for_agent(agent)
        b.do = lambda tool, **args: BY_NAME[tool].run(ctx, {"window": str(b.hwnd), **args})
        b.use = lambda element, action="press", **args: b.do("interact_with_ui_element", element=element, action=action, **args)
        b.label = lambda: [e.name for e in b.s.list_elements(win32.window(b.hwnd))[0] if e.kind == "Text"]
        b.find = lambda name: next(e for e in b.s.list_elements(win32.window(b.hwnd))[0] if e.name == name)
        yield b
    finally:
        proc.kill()                       # this test's own window
        proc.wait(10)


def test_seeing_the_window(bench):
    r = bench.do("get_desktop_state")
    assert TITLE in r.content and "MONITORS: 1:" in r.content
    r = bench.do("get_ui_elements")
    for want in ("Button 'Count up'", "Edit 'Name field'", "CheckBox 'Option A' (off)", "'Not available' (disabled)",
                 "password field"):
        assert want in r.content, want
    r = bench.do("capture_window")
    assert "Delete everything" in r.content and "Count up" in r.content      # read by Windows OCR


def test_pressing_is_verified_by_its_result(bench):
    r = bench.use("Count up", expect="Count: 1")
    assert "VERIFICATION: verified" in r.content, r.content
    r = bench.use("Does nothing")
    assert not r.ok and "no visible effect" in r.content, r.content
    r = bench.use("Slow", expect="Slow done")
    assert "VERIFICATION: verified" in r.content, r.content
    r = bench.use("Not available")
    assert not r.ok and "disabled" in r.content


def test_fields_boxes_and_passwords(bench):
    r = bench.use("Name field", "set_text", value="Grüße 漢字")
    assert "verified" in r.content and bench.find("Name field").value == "Grüße 漢字", r.content
    r = bench.use("Option A", "toggle")
    assert "VERIFICATION: verified" in r.content and bench.find("Option A").toggle == 1
    r = bench.use("Password field", "set_text", value="x")
    assert not r.ok and "password" in r.content
    r = bench.use("Password field", "focus")
    r = bench.do("keyboard_type", text="abc")
    assert not r.ok and "password" in r.content


def test_real_keys_and_shortcuts(bench):
    bench.use("Name field", "focus")
    r = bench.do("keyboard_type", text="real keys äß 42")
    assert "VERIFICATION: verified" in r.content, r.content
    bench.do("keyboard_shortcut", keys="shift+home")          # this old kind of field has no Ctrl+A
    bench.do("keyboard_type", text="second")
    assert bench.find("Name field").value == "second"
    bench.use("Count up", "focus")
    r = bench.do("keyboard_type", text="a b")
    assert not r.ok and "not a text field" in r.content and "Count: 0" in bench.label()


def test_consequential_presses_wait_for_the_user_even_in_yolo_mode(bench):
    bench.answer = "no"
    r = bench.use("Delete everything")
    assert not r.ok and "declined" in r.content and "DELETED" not in bench.label() and len(bench.asked) == 1
    x, y = bench.find("Delete everything").center
    r = bench.do("mouse_click", x=x, y=y)
    assert not r.ok and "DELETED" not in bench.label() and len(bench.asked) == 2      # by coordinates as well
    bench.answer = "yes"
    r = bench.use("Delete everything", expect="DELETED")
    assert "VERIFICATION: verified" in r.content and "DELETED" in bench.label()


def test_a_dialog_is_seen_and_its_ok_is_understood(bench):
    r = bench.use("Ask me")
    assert r.ok and "Overwrite file" in r.content, r.content
    r = bench.do("get_desktop_state")
    assert "DIALOG" in r.content and "already exists" in r.content, r.content
    bench.answer = "no"
    r = bench.do("interact_with_ui_element", element="OK", window="Overwrite file")
    assert not r.ok and "already exists" in bench.asked[-1]
    r = bench.do("interact_with_ui_element", element="Cancel", window="Overwrite file")
    assert r.ok and "OVERWRITTEN" not in bench.label(), r.content


def test_mouse_from_a_capture_and_its_limits(bench):
    bench.do("capture_window", read="none")
    n, shot = max(bench.s.shots.items())
    x, y = shot.to_image(*bench.find("Count up").center)
    r = bench.do("mouse_click", x=x, y=y, capture=n, expect="Count: 1")
    assert "VERIFICATION: verified" in r.content and "Button 'Count up'" in r.content, r.content
    w = win32.window(bench.hwnd)
    r = bench.do("mouse_click", x=max(0, w.left - 40), y=w.top + 50)
    assert not r.ok and "nothing was clicked" in r.content
    lx, ly = bench.find("Item 3").center
    r = bench.do("mouse_scroll", amount=5, x=lx, y=ly)
    assert "VERIFICATION: verified" in r.content, r.content
    r = bench.do("mouse_move", x=lx, y=ly)
    assert r.ok and max(abs(win32.cursor()[0] - lx), abs(win32.cursor()[1] - ly)) <= 2


def test_moving_and_closing_windows(bench):
    r = bench.do("switch_window", x=60, y=60, width=800, height=660)
    assert "VERIFICATION: verified" in r.content, r.content
    w = win32.window(bench.hwnd)
    assert abs(w.left - 60) <= 12 and abs(w.width - 800) <= 12
    for state in ("minimize", "restore", "maximize", "restore", "front"):
        r = bench.do("switch_window", state=state)
        assert "VERIFICATION: verified" in r.content, (state, r.content)
    r = bench.do("close_application")
    assert "VERIFICATION: verified" in r.content, r.content


def test_stop_interrupts_typing_at_once(bench):
    bench.use("Name field", "focus")
    threading.Timer(0.9, bench.cancel.set).start()
    started = time.monotonic()
    with pytest.raises(KeyboardInterrupt):
        bench.do("keyboard_type", text="x" * 4900)
    took = time.monotonic() - started
    bench.cancel.clear()
    time.sleep(0.3)
    first = len(bench.find("Name field").value)
    time.sleep(0.5)
    assert took < 2.5 and len(bench.find("Name field").value) == first < 4900       # nothing arrives afterwards
    assert bench.s.records[-1].execution == "stopped"


def test_a_workflow_runs_checks_and_stops(bench):
    h = str(bench.hwnd)
    r = bench.do("execute_desktop_workflow", goal="fill in and count", steps=[
        {"do": "switch", "window": h}, {"do": "set_text", "element": "Name field", "value": "flow", "window": h},
        {"do": "press", "element": "Count up", "window": h, "expect": "Count: 1"}])
    assert r.ok and "ALL 3 STEPS VERIFIED" in r.content, r.content
    r = bench.do("execute_desktop_workflow", goal="goes wrong", steps=[
        {"do": "press", "element": "Does nothing", "window": h}, {"do": "press", "element": "Count up", "window": h}])
    assert not r.ok and "0 of 2 steps done" in r.content and "Count: 1" in bench.label()


def test_jarvis_does_not_operate_its_own_window(bench, monkeypatch):
    monkeypatch.setattr(win32, "ancestors", lambda: {bench.proc.pid})
    r = bench.use("Count up")
    assert not r.ok and "own window" in r.content and "Count: 0" in bench.label()
    assert uia.focused() is not None
