"""Computer control: routing, policy, privacy, and the act-and-verify step. Nothing here touches the real desktop."""
from __future__ import annotations

import json
import os
import struct
import threading
import time
import types
import zlib

import pytest

from jarvis.control import apps, mode, policy, session as ses, uia, win32
from jarvis.tools.base import ToolContext
from jarvis.tools.control_tools import ACTING, BY_NAME, CONTROL_TOOLS
from test_agent_loop import ScriptedProvider, make_agent, text_turn, tool_turn

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows only")

APPS = ["Notepad", "Calculator", "Autodesk Fusion", "Settings", "Microsoft Edge", "File Explorer", "OneNote"]


def win(process="notepad.exe", title="x", cls="Notepad", hwnd=11, **kw):
    return win32.Window(hwnd, title, cls, 999999, process, 0, 0, 900, 700, **kw)


def el(kind="Button", name="", can=("invoke",), **kw):
    base = dict(ref=1, kind=kind, name=name, value="", aid="x", cls="", pid=1, rect=(0, 0, 10, 10), enabled=True,
                offscreen=False, focused=False, password=False, selected=None, toggle=None, expand=None, readonly=False,
                can=can, depth=1, rid=(1, 2))
    return uia.Element(**{**base, **kw})


# -- when the tools are offered -----------------------------------------------------------

@pytest.mark.parametrize("text", [
    "What is on my screen?", "which application is open", "take a screenshot", "Open Notepad and type hello",
    "launch calculator", "Is there an error dialog?", "close the calculator app", "open Fusion 360 and look at the model",
    "minimize the window", "Open AutoCAD and draw a circle.", "Take a picture of the Settings window and describe it", "right-click the icon", "My Bluetooth is not working", "switch to the Notepad window"])
def test_desktop_requests_are_recognised(text):
    assert mode.wants_desktop(text, lambda: APPS), text


@pytest.mark.parametrize("text", [
    "open the file README.md", "run the tests", "start the server", "explain Bernoulli's theorem", "close the file handle in app.py",
    "open the project and find the bug", "what does this function do", "write a screen saver in Python", "focus on the parser",
    "start with the tests, then go to the next module", "launch a subagent"])
def test_ordinary_requests_are_not(text):
    assert not mode.wants_desktop(text, lambda: APPS), text


def test_a_web_request_stays_a_web_request_and_follow_ups_continue():
    assert not mode.wants_desktop("open https://x.org and click the link", lambda: APPS, web_kind="open")
    assert mode.wants_desktop("now click Save", lambda: APPS, last_was_desktop=True)
    assert not mode.wants_desktop("now click Save", lambda: APPS)
    assert not mode.wants_desktop("explain how this works", lambda: APPS, last_was_desktop=True)


# -- what needs approval ---------------------------------------------------------------------

@pytest.mark.parametrize("name", ["Delete", "Send", "Uninstall", "Install now", "Pay €20", "Submit", "Empty Recycle Bin", "Save",
                                  "Sign in", "Publish", "Restart now", "&Delete", "Don't save", "Accept all"])
def test_consequential_buttons_are_asked(name):
    assert policy.press(el(name=name), win())[0] == policy.ASK


@pytest.mark.parametrize("name", ["Bold", "Next page", "View", "Seven", "Close Tab", "Back", "Sender details", "Payload"])
def test_ordinary_buttons_are_not(name):
    assert policy.press(el(name=name), win())[0] == policy.CONTROL


def test_ok_means_what_its_dialog_says():
    ok = el(name="OK")
    assert policy.press(ok, win(), "About this program. Version 3")[0] == policy.CONTROL
    level, why = policy.press(ok, win(), "Report.txt already exists. Do you want to replace it?")
    assert level == policy.ASK and "already exists" in why


def test_unknown_and_password_controls_and_settings():
    assert policy.press(None, win())[0] == policy.ASK
    assert policy.press(el(name="", aid=""), win())[0] == policy.ASK
    assert policy.press(el("Edit", "PIN", password=True), win())[0] == policy.REFUSE
    assert policy.press(el("CheckBox", "Bluetooth", can=("toggle",)), win("SystemSettings.exe"))[0] == policy.ASK
    assert policy.press(el("ListItem", "Bluetooth & devices"), win("SystemSettings.exe"))[0] == policy.CONTROL


def test_command_lines_are_asked_with_the_command_shown():
    level, why = policy.text_input("del /s C:\\x", win("cmd.exe", cls="ConsoleWindowClass"), None)
    assert level == policy.ASK and "del /s C:\\x" in why
    assert policy.text_input("x", win("WindowsTerminal.exe", cls="CASCADIA_HOSTING_WINDOW_CLASS"), None)[0] == policy.ASK
    assert policy.text_input("format d:", win("explorer.exe", "Run", "#32770"), el("Edit"))[0] == policy.ASK
    assert policy.text_input("hello", win(), el("Edit"))[0] == policy.CONTROL
    assert policy.text_input("secret", win(), el("Edit", password=True))[0] == policy.REFUSE
    assert policy.text_input("hi\n", win("slack.exe"), el("Edit"))[0] == policy.ASK


@pytest.mark.parametrize("keys,process,level", [
    ("ctrl+c", "notepad.exe", "control"), ("shift+delete", "explorer.exe", "ask"), ("Delete", "explorer.exe", "ask"),
    ("alt+f4", "notepad.exe", "ask"), ("ctrl+s", "notepad.exe", "ask"), ("win+r", "explorer.exe", "ask"),
    ("enter", "cmd.exe", "ask"), ("enter", "chrome.exe", "ask"), ("ctrl+v", "explorer.exe", "ask"),
    ("ctrl+enter", "outlook.exe", "ask"), ("win+l", "notepad.exe", "refuse"), ("ctrl+alt+del", "notepad.exe", "refuse"),
    ("f5", "notepad.exe", "control")])
def test_shortcuts(keys, process, level):
    assert policy.shortcut(keys, win(process, cls="x"), el("ListItem", "file.txt"))[0] == level


def test_secret_apps_and_own_windows_are_refused(monkeypatch):
    assert policy.window(win("consent.exe"), False)[0] == policy.REFUSE
    assert policy.window(win("KeePass.exe"), False)[0] == policy.REFUSE
    monkeypatch.setattr(win32, "ancestors", lambda: {4242})
    assert policy.is_own(win("msedge.exe", "demo - Jarvis"))
    own = win("WindowsTerminal.exe")
    own.pid = 4242
    assert policy.is_own(own) and not policy.is_own(win())
    assert policy.window(own, True)[0] == policy.REFUSE


# -- a session on a pretend desktop ----------------------------------------------------------------

class Desk:
    """One window whose content is `text`; input functions are replaced, so nothing real is touched."""

    def __init__(self, monkeypatch, tmp_path, *, yes="yes", mode_="default"):
        self.text, self.asked, self.yes = "start", [], yes
        self.w = win(active=True)
        self.control = types.SimpleNamespace(cancel=threading.Event(), paused=False, hold=lambda: None)
        self.events = []
        console = types.SimpleNamespace(control=self.control, emit=lambda kind, **d: self.events.append((kind, d)))
        config = {"control_data_dir": str(tmp_path / "ctl"), "control_max_actions": 6, "control_enabled": True,
                  "provider": "local"}
        perms = types.SimpleNamespace(mode=mode_, asker=self.ask)
        self.agent = types.SimpleNamespace(config=config, console=console, permissions=perms, provider=None)
        self.s = ses.DesktopSession(config, console, self.agent)
        self.agent._desktop_session = self.s
        self.ctx = ToolContext(config=config, project_root=tmp_path, agent=self.agent)
        for name, fn in {"check_desktop": lambda: None, "window": lambda h: self.w if h == self.w.hwnd else None,
                         "windows": lambda: [self.w], "foreground": lambda: self.w, "activate": lambda h, **k: True,
                         "is_elevated": lambda pid=None: False, "ancestors": lambda: set(),
                         "release_modifiers": lambda: None}.items():
            monkeypatch.setattr(win32, name, fn)
        monkeypatch.setattr(self.s, "look", lambda h: ses.Look(
            11, frozenset({11}), "x", (("Text", self.text, "", None, None, None, True, False),), None, self.text))
        monkeypatch.setattr(self.s, "_show", lambda w: None)
        monkeypatch.setattr(self.s, "dialog_text", lambda w: "")

    def ask(self, tool, args, risk, note=""):
        self.asked.append((risk, note))
        return self.yes

    def act(self, do=None, **kw):
        kw.setdefault("action", "press")
        return self.s.act(None, {}, w=self.w, do=do or (lambda w: None), settle=0.2, **kw)

    def set(self, text):
        self.text = text


@pytest.fixture
def desk(monkeypatch, tmp_path):
    return Desk(monkeypatch, tmp_path)


def test_executed_is_not_verified(desk):
    r = desk.act()
    assert (r.execution, r.verification) == ("executed", ses.NO_EFFECT)
    r = desk.act(lambda w: desk.set("other"), action="b")
    assert r.verification == ses.CHANGED
    r = desk.act(lambda w: desk.set("Saved"), action="c", expect="saved")
    assert r.verification == ses.VERIFIED
    r = desk.act(lambda w: desk.set("Oops"), action="d", expect="done")
    assert r.verification == ses.CHANGED and "did not appear" in r.detail


def test_text_that_was_there_before_proves_nothing(desk):
    desk.set("Saved")
    assert desk.act(expect="saved").verification == ses.NO_EFFECT


def test_consequential_actions_ask_every_time_in_every_mode(monkeypatch, tmp_path):
    d = Desk(monkeypatch, tmp_path, mode_="yolo")
    for n in range(2):
        d.act(lambda w: d.set(str(n)), level=policy.ASK, reason="it deletes")
    assert len(d.asked) == 2 and all("it deletes" in note and risk == "dangerous" for risk, note in d.asked)
    d.act(lambda w: d.set("z"), action="plain")
    assert len(d.asked) == 2                  # yolo: ordinary control is not asked


def test_an_application_is_asked_once_per_task(desk):
    desk.act(lambda w: desk.set("1"))
    desk.act(lambda w: desk.set("2"))
    assert len(desk.asked) == 1
    desk.s.begin_turn()
    desk.act(lambda w: desk.set("3"))
    assert len(desk.asked) == 2


def test_declined_refused_and_unattended_do_nothing(monkeypatch, tmp_path):
    done = []
    d = Desk(monkeypatch, tmp_path, yes="no")
    r = d.act(lambda w: done.append(1), level=policy.ASK, reason="x")
    assert r.execution == "declined" and not done
    r = d.act(lambda w: done.append(1), action="b", level=policy.REFUSE, reason="locked")
    assert r.execution == "refused" and not done
    d.agent.permissions.asker = None
    r = d.act(lambda w: done.append(1), action="c", level=policy.ASK, reason="x")
    assert r.execution == "declined" and not done
    d.agent.permissions.mode = "plan"
    assert d.act(lambda w: done.append(1), action="d").execution == "refused" and not done


def test_an_elevated_window_is_not_touched(desk, monkeypatch):
    monkeypatch.setattr(win32, "is_elevated", lambda pid=None: pid is not None)
    r = desk.act()
    assert r.execution == "refused" and "administrator" in r.detail


def test_the_same_failure_is_not_repeated_endlessly_and_actions_are_bounded(desk):
    ran = []
    for _ in range(4):
        last = desk.act(lambda w: ran.append(1))
    assert len(ran) == 2 and last.execution == "refused" and "already failed twice" in last.detail
    for n in range(4):
        last = desk.act(lambda w: ran.append(1), action=f"other {n}")
    assert "limit of 6" in last.detail


def test_stop_ends_an_action_and_is_recorded(desk):
    def slow(w):
        desk.control.cancel.set()
        desk.s.sleep(5)
    t = time.monotonic()
    with pytest.raises(KeyboardInterrupt):
        desk.act(slow)
    assert time.monotonic() - t < 1 and desk.s.records[-1].execution == "stopped"


def test_a_fault_in_jarvis_is_not_blamed_on_the_user(desk):
    r = desk.act(lambda w: {}["x"])
    assert r.execution == "failed" and "internal error" in r.detail and "stopped" not in r.detail


def test_closing_a_window_jarvis_did_not_open_is_asked_even_in_yolo(monkeypatch, tmp_path):
    """Found with the real model: it chose to close the window the user was working in."""
    d = Desk(monkeypatch, tmp_path, yes="no", mode_="yolo")
    closed = []
    monkeypatch.setattr(win32, "close", lambda h: closed.append(h))
    r = BY_NAME["close_application"].run(d.ctx, {"window": "11"})
    assert not r.ok and not closed and "did not open this window" in d.asked[0][1]
    d.s.opened.add(11)
    BY_NAME["close_application"].run(d.ctx, {"window": "11"})
    assert closed == [11] and len(d.asked) == 1


def test_pause_holds_the_action(desk):
    held = []
    desk.control.paused = True

    def hold():
        held.append(1)
        desk.control.paused = False
    desk.control.hold = hold
    desk.act(lambda w: desk.set("2"))
    assert held and ("control", {"state": "paused"}) in desk.events


def test_typed_text_is_in_no_record(desk, monkeypatch, tmp_path):
    field = el("Edit", "Name", focused=True)
    monkeypatch.setattr(uia, "focused", lambda tick=None: field)
    monkeypatch.setattr(uia, "text_of", lambda *a, **k: "hunter2-phrase")
    monkeypatch.setattr(win32, "type_text", lambda text, tick: tick())
    r = BY_NAME["keyboard_type"].run(desk.ctx, {"text": "hunter2-phrase"})
    assert "VERIFICATION: verified" in r.content
    stored = (tmp_path / "ctl" / "history.jsonl").read_text(encoding="utf-8")
    assert "type 14 characters" in stored and "hunter2" not in stored + json.dumps(desk.events, default=str)


def test_nothing_is_typed_unless_a_text_field_has_the_focus(desk, monkeypatch):
    """Found on the real desktop: a pop-up had the focus, and the spaces in the text pressed a link in it."""
    typed = []
    monkeypatch.setattr(win32, "type_text", lambda text, tick: typed.append(text))
    for f in (el("Link", "Privacy statement"), el("Button", "OK"), None, el("Edit", "Password", password=True)):
        monkeypatch.setattr(uia, "focused", lambda tick=None, f=f: f)
        r = BY_NAME["keyboard_type"].run(desk.ctx, {"text": "a b c"})
        assert not r.ok and not typed, r.content


def test_calculator_takes_sums_but_no_other_text(desk, monkeypatch):
    """Found with the real model: Calculator has no text field, so nothing could be typed there."""
    typed = []
    desk.w.process = "CalculatorApp.exe"
    monkeypatch.setattr(uia, "focused", lambda tick=None: el("Text", "Display is 0"))
    monkeypatch.setattr(win32, "type_text", lambda text, tick: (tick(), typed.append(text), desk.set("Display is 444")))
    r = BY_NAME["keyboard_type"].run(desk.ctx, {"text": "37*12=", "expect": "Display is 444"})
    assert "VERIFICATION: verified" in r.content and typed == ["37*12="]
    pressed = []
    monkeypatch.setattr(win32, "keys", pressed.append)
    BY_NAME["keyboard_type"].run(desk.ctx, {"text": "37*12=", "enter": True})
    assert not pressed                            # '=' and Enter together gave 5,328
    assert not BY_NAME["keyboard_type"].run(desk.ctx, {"text": "hello"}).ok and len(typed) == 2


def test_a_save_without_visible_effect_says_how_to_check_it(desk, monkeypatch):
    monkeypatch.setattr(uia, "focused", lambda tick=None: el("Document", "Text editor"))
    monkeypatch.setattr(win32, "keys", lambda combo: None)
    r = BY_NAME["keyboard_shortcut"].run(desk.ctx, {"keys": "ctrl+s"})
    assert "no visible effect" in r.content and "check the file itself" in r.content


def test_typing_stops_when_the_focus_moves(desk, monkeypatch):
    now = [el("Edit", "A")]
    monkeypatch.setattr(uia, "focused", lambda tick=None: now[0])

    def typing(text, tick):
        tick()
        now[0] = el("Link", "B", rid=(9,))
        tick()
    monkeypatch.setattr(win32, "type_text", typing)
    r = BY_NAME["keyboard_type"].run(desk.ctx, {"text": "abcdefghijkl"})
    assert not r.ok and "focus moved to Link 'B'" in r.content


def test_a_click_outside_the_meant_window_is_not_made(desk, monkeypatch):
    clicks = []
    monkeypatch.setattr(win32, "click", lambda *a: clicks.append(a))
    monkeypatch.setattr(win32, "virtual_screen", lambda: (0, 0, 1920, 1080))
    monkeypatch.setattr(win32, "root_at", lambda x, y: 77)
    r = BY_NAME["mouse_click"].run(desk.ctx, {"x": 5, "y": 5, "window": "11"})
    assert not r.ok and "nothing was clicked" in r.content
    r = BY_NAME["mouse_click"].run(desk.ctx, {"x": 5000, "y": 5})
    assert not r.ok and "outside the screen" in r.content
    assert not clicks


def test_a_workflow_stops_at_the_first_unconfirmed_step(desk, monkeypatch):
    ran = []

    def fake(name, ok):
        def run(ctx, args):
            ran.append(name)
            from jarvis.tools.base import ToolResult
            return ToolResult(ok, f"VERIFICATION: {'verified' if ok else 'failed'}",
                              metadata={"control": {"verification": "verified" if ok else "failed"}})
        return run
    monkeypatch.setattr(BY_NAME["switch_window"], "run", fake("switch", True), raising=False)
    monkeypatch.setattr(BY_NAME["interact_with_ui_element"], "run", fake("press", False), raising=False)
    monkeypatch.setattr(BY_NAME["close_application"], "run", fake("close", True), raising=False)
    r = BY_NAME["execute_desktop_workflow"].run(desk.ctx, {"goal": "g", "steps": [
        {"do": "switch", "window": "x"}, {"do": "press", "element": "Go"}, {"do": "close", "window": "x"}]})
    assert not r.ok and ran == ["switch", "press"] and "WORKFLOW STOPPED" in r.content and "1 of 3" in r.content
    assert desk.s.workflows[-1]["result"] == "failed"
    ran.clear()
    r = BY_NAME["execute_desktop_workflow"].run(desk.ctx, {"goal": "g", "steps": [{"do": "switch", "window": "x"},
                                                                                  {"do": "press"}]})
    assert not r.ok and not ran and "Nothing was run" in r.content


def test_a_remote_model_gets_no_screen_contents(desk):
    desk.agent.config["provider"] = "openai"
    desk.agent.config["base_url"] = "https://api.example.com/v1"
    r = BY_NAME["get_desktop_state"].run(desk.ctx, {})
    assert not r.ok and "another machine" in r.content
    desk.agent.config["base_url"] = "http://localhost:11434"
    assert ses.model_is_local(desk.agent.config)


def test_the_lock_screen_counts_as_a_secure_screen(monkeypatch):
    """Found when the computer locked during a run: the lock page is an ordinary window on the ordinary desktop."""
    monkeypatch.setattr(win32, "process_path", lambda pid: r"C:\Windows\SystemApps\LockApp\LockApp.exe")
    with pytest.raises(win32.SecureDesktop):
        win32.check_desktop()


# -- in the agent ----------------------------------------------------------------------------------------

def test_the_tools_are_offered_only_on_desktop_turns(config, monkeypatch):
    monkeypatch.setattr(apps, "installed", lambda *a, **k: [apps.App(n, n) for n in APPS])
    agent = make_agent(config, ScriptedProvider([text_turn("ok"), text_turn("I looked."), text_turn("ok")]))
    agent.run_turn("what does app.py do?")
    assert not CONTROL_TOOLS & agent.allowed_tool_names()
    agent.run_turn("what is on my screen?")
    assert CONTROL_TOOLS <= agent.allowed_tool_names()
    agent.run_turn("explain Bernoulli's theorem")
    assert not CONTROL_TOOLS & agent.allowed_tool_names()


def test_web_tools_are_withheld_once_the_screen_was_read(config, monkeypatch):
    from jarvis.tools.web_tools import NETWORK_TOOLS
    agent = make_agent(config, ScriptedProvider([]))
    agent._web_turn = agent._desktop_turn = True
    s = ses.for_agent(agent)
    assert NETWORK_TOOLS <= agent.allowed_tool_names()
    s.screen_read = True
    assert not NETWORK_TOOLS & agent.allowed_tool_names()


def test_the_answer_ends_with_jarvis_own_record(config, monkeypatch):
    """The model claims success; the record of what happened is added by code."""
    tool = BY_NAME["close_application"]

    def run(ctx, args):
        from jarvis.tools.base import ToolResult
        ses.for_agent(ctx.agent).records.append(ses.Record(1, "t", "", "close Notepad", "", "", "executed", ses.NO_EFFECT,
                                                           "the window is still open"))
        return ToolResult(False, "VERIFICATION: no visible effect")
    monkeypatch.setattr(tool, "run", run, raising=False)
    agent = make_agent(config, ScriptedProvider([tool_turn("close_application", {"window": "Notepad"}),
                                                 text_turn("Done, I closed it."), text_turn("Done, I closed it.")]))
    out = agent.run_turn("close the notepad window")
    assert "Desktop actions" in out and "0 verified" in out and "the window is still open" in out


def test_a_record_written_by_the_model_is_removed(config):
    """Found with the real model: it copied the record's form, with actions that never happened."""
    fake = "I closed it.\n\n---\n\n**Desktop actions** (1; 1 verified)\n- close Calculator: **verified**"
    agent = make_agent(config, ScriptedProvider([text_turn(fake), text_turn(fake)]))
    out = agent.run_turn("close the calculator window")
    assert "I closed it." in out and "Desktop actions" not in out
    assert not any("Desktop actions" in str(m.get("content")) for m in agent.messages if m["role"] == "assistant")


def test_looking_again_after_an_action_is_not_a_repeat(config):
    agent = make_agent(config, ScriptedProvider([]))
    agent._desktop_turn = True
    from jarvis.tools.base import ToolResult
    for _ in range(3):
        agent._count_call("get_desktop_state", {}, ToolResult(True, "x"))
    assert agent._repeat_note("get_desktop_state", {})
    agent._count_call("keyboard_type", {"text": "a"}, ToolResult(True, "x"))
    assert not agent._repeat_note("get_desktop_state", {})
    assert "keyboard_type" in ACTING and "get_ui_elements" not in ACTING


# -- pictures and coordinates -------------------------------------------------------------------------------

def test_coordinates_map_both_ways_on_any_monitor():
    s = win32.Shot(b"", 1280, 720, -1920, 40, 2 / 3)          # a monitor to the left of the main one
    assert s.to_screen(0, 0) == (-1920, 40) and s.to_screen(640, 360) == (-960, 580)
    x, y = s.to_image(*s.to_screen(333, 222))
    assert abs(x - 333) <= 1 and abs(y - 222) <= 1


def test_png_is_valid():
    png = win32.png_encode(bytes([255, 0, 0, 0]) * 6, 3, 2)     # blue, in BGRX order
    assert png.startswith(b"\x89PNG") and struct.unpack(">II", png[16:24]) == (3, 2)
    n = struct.unpack(">I", png[33:37])[0]
    assert zlib.decompress(png[41:41 + n])[1:4] == b"\x00\x00\xff"


def test_key_names():
    assert win32.parse_keys("Ctrl + Shift+s") == [0x11, 0x10, ord("S")]
    with pytest.raises(win32.ControlError):
        win32.parse_keys("ctrl+banana")


def test_application_names(monkeypatch):
    monkeypatch.setattr(apps, "installed", lambda *a, **k: [apps.App(n, n) for n in APPS])
    assert apps.find("fusion 360")[0].name == "Autodesk Fusion" and apps.find("the Calculator app")[0].name == "Calculator"
    assert apps.find("AutoCAD") == (None, [])
    assert apps.matches(win("SystemSettings.exe", "Settings"), "settings")


def test_a_start_up_screen_is_not_the_application(desk, monkeypatch):
    """Found with Fusion 360: its splash screen was reported as the open application."""
    splash = win("Fusion360.exe", "Autodesk Fusion", hwnd=77)
    shown = [desk.w]
    monkeypatch.setattr(apps, "installed", lambda *a, **k: [apps.App("Autodesk Fusion", "f")])
    monkeypatch.setattr(apps, "start", lambda app, path="": shown.append(splash))
    monkeypatch.setattr(win32, "windows", lambda: list(shown))
    monkeypatch.setattr(win32, "has_title_bar", lambda h: False)
    r = BY_NAME["launch_application"].run(desk.ctx, {"name": "Fusion 360", "timeout": 3})
    assert "start-up screen" in r.content and "VERIFICATION: verified" not in r.content
    monkeypatch.setattr(win32, "has_title_bar", lambda h: True)
    shown.remove(splash)
    r = BY_NAME["launch_application"].run(desk.ctx, {"name": "Fusion 360", "timeout": 3})
    assert "VERIFICATION: verified" in r.content


def test_programs_are_not_started_by_path(tmp_path):
    f = tmp_path / "x.txt"
    f.write_text("x")
    with pytest.raises(win32.ControlError):
        apps.start(apps.App("Calculator", "c"), str(f))
    with pytest.raises(win32.ControlError):
        apps.start(apps.App("Notepad", "n"), str(tmp_path / "missing.txt"))


# -- the desktop as it is now, in a conversation that goes on -------------------------------

@pytest.mark.parametrize("text", [
    "Tell me the open applications", "List the running applications", "how many windows are open", "Is Notepad open?",
    "list all open apps", "which window is active", "No check again what all applications are oepn"])
def test_questions_about_the_present_state_are_recognised(text):
    assert mode.asks_state(text, lambda: APPS) and mode.wants_desktop(text, lambda: APPS)


@pytest.mark.parametrize("text", ["and now?", "check again", "what about now", "what else is open?", "Is it still open?",
                                  "tell me what is going on in the edge window", "The other edge window"])
def test_follow_ups_look_again_only_after_an_earlier_look(text):
    assert mode.asks_state(text, lambda: APPS, seen=True)
    assert not mode.wants_desktop(text, lambda: APPS)


@pytest.mark.parametrize("text", [
    "which functions are open in the api module", "Is the store open on Sunday?", "Is the circuit open or closed?",
    "check again the tests in test_foo.py", "explain how a heat pump works", "how do I open a file in python",
    "write tests for the window class", "explain the sliding window algorithm code"])
def test_other_questions_never_look_at_the_desktop(text):
    assert not mode.wants_desktop(text, lambda: APPS, seen=True)


class Now:
    """A simulated desktop whose windows the test opens and closes."""

    def __init__(self, monkeypatch):
        self.windows, self.fault = [], None
        monkeypatch.setattr(apps, "installed", lambda home: [types.SimpleNamespace(name=n) for n in APPS])
        monkeypatch.setattr(win32, "AVAILABLE", True)
        monkeypatch.setattr(win32, "check_desktop", self.check)
        monkeypatch.setattr(win32, "windows", lambda: list(self.windows))
        monkeypatch.setattr(win32, "foreground", lambda: next((w for w in self.windows if w.active), None))
        monkeypatch.setattr(win32, "app_name", lambda w: {"msedge.exe": "Microsoft Edge"}.get(
            w.process, w.process.split(".")[0].title()))
        monkeypatch.setattr(ses.DesktopSession, "dialog_text", lambda self, w: "")
        monkeypatch.setattr(uia, "focused", lambda tick: None)

    def check(self):
        if self.fault:
            raise win32.ControlError(self.fault)

    def show(self, *wins):
        self.windows = list(wins)


@pytest.fixture
def now(monkeypatch):
    return Now(monkeypatch)


def sent(provider, i=-1):
    return "\n".join(str(m.get("content") or "") for m in provider.calls[i]["messages"] if m["role"] != "system")


def tool_results(provider, i=-1):
    return [m["content"] for m in provider.calls[i]["messages"] if m["role"] == "tool"]


NOTE, EDGE = win(title="todo-list", hwnd=1, active=True), win("msedge.exe", "Weather", "Chrome_WidgetWin_1", hwnd=2)


def test_every_question_in_one_conversation_gets_a_new_look(config, now):
    provider = ScriptedProvider([text_turn("a")] * 3)
    agent = make_agent(config, provider)
    q = "Which applications are open?"
    now.show(NOTE)
    agent.run_turn(q)
    assert "todo-list" in tool_results(provider)[-1]
    now.show(win("calculatorapp.exe", "Sums", hwnd=3, active=True))          # one closed, one opened
    agent.run_turn(q)
    assert "Sums" in tool_results(provider)[-1] and "todo-list" not in sent(provider)
    now.show(EDGE)
    agent.run_turn(q)                                                         # the same words a third time
    assert "Weather" in tool_results(provider)[-1] and "Sums" not in sent(provider)
    assert agent.stats["tool_calls"] == 3


def test_the_active_window_is_the_one_in_front_now(config, now):
    provider = ScriptedProvider([text_turn("a")] * 2)
    agent = make_agent(config, provider)
    now.show(NOTE, EDGE)
    agent.run_turn("which window is active?")
    assert "ACTIVE WINDOW: todo-list" in tool_results(provider)[-1]
    now.show(win("msedge.exe", "Weather", hwnd=2, active=True), win(title="todo-list", hwnd=1))
    agent.run_turn("and now?")
    assert "ACTIVE WINDOW: Weather" in tool_results(provider)[-1]


def test_applications_are_counted_by_windows_not_processes(config, now):
    provider = ScriptedProvider([text_turn("a")])
    now.show(NOTE, EDGE, win("msedge.exe", "Mail", hwnd=4), win("msedge.exe", "Save as", "#32770", hwnd=5, owner=4))
    make_agent(config, provider).run_turn("List the running applications")
    text = tool_results(provider)[-1]
    assert "OPEN APPLICATIONS (2), counted by visible windows" in text
    assert "Microsoft Edge: 2 windows" in text and "Notepad: 1 window (active)" in text


def test_a_failed_look_is_reported_and_no_old_list_is_offered(config, now):
    provider = ScriptedProvider([text_turn("a")] * 2)
    agent = make_agent(config, provider)
    now.show(NOTE)
    agent.run_turn("Which applications are open?")
    now.fault = "the screen is locked"
    agent.run_turn("check again")
    last = tool_results(provider)[-1]
    assert "the screen is locked" in last and "NOT known" in last
    assert "todo-list" not in sent(provider)


def test_after_compaction_the_summary_holds_no_window_list_and_a_follow_up_looks_again(config, now):
    class Summing(ScriptedProvider):
        def complete(self, messages, **kw):
            self.asked = messages[-1]["content"]
            return "The user asked about the desktop."

    provider = Summing([text_turn("a")] * 6)
    agent = make_agent(config, provider)
    now.show(NOTE)
    agent.run_turn("Which applications are open?")
    for _ in range(3):
        agent.run_turn("explain how a heat pump works")
    agent.compact_now()
    assert "todo-list" not in provider.asked
    assert "out of date" in str(agent.messages[0]["content"])
    now.show(EDGE)
    agent.run_turn("what about now?")
    assert "Weather" in tool_results(provider)[-1]


def test_a_resumed_conversation_looks_again(config, now, project, tmp_path):
    from jarvis.session import Session
    session = Session.create(tmp_path / "sessions", project)
    now.show(NOTE)
    make_agent(config, ScriptedProvider([text_turn("a")]), session=session).run_turn("Which applications are open?")
    provider = ScriptedProvider([text_turn("b")])
    agent = make_agent(config, provider)
    agent.restore_session(Session.load(session.path))
    now.show(EDGE)
    agent.run_turn("and now?")
    assert "Weather" in tool_results(provider)[-1] and "todo-list" not in sent(provider)
