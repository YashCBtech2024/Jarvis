"""What may be done without asking, what needs the user's approval each time, and what is refused.

The rules read what is about to be pressed, not what the model says it is for.
They hold in every permission mode, bypass ("yolo") included.
"""
from __future__ import annotations

import re

from .uia import Element
from .win32 import Window

CONTROL, ASK, REFUSE = "control", "ask", "refuse"

_CONSEQUENTIAL = re.compile(
    r"(?i)\b(?:delete|remove|erase|discard|don'?t save|do not save|uninstall|install|update now|upgrade|format|"
    r"reset|restore|wipe|clear (?:all|history|data)|empty|overwrite|replace|send|submit|publish|post|tweet|share|"
    r"upload|reply|forward|comment|buy|pay|purchase|order|check ?out|subscribe|unsubscribe|donate|transfer|withdraw|"
    r"trade|sell|bid|confirm|approve|allow|grant|accept|agree|authori[sz]e|sign[ -]?(?:in|up|out)|log[ -]?(?:in|out|on|off)|"
    r"register|create account|shut ?down|restart|reboot|sleep|hibernate|turn o(?:n|ff)|enable|disable|"
    r"(?:dis)?connect|pair|forget|block|unblock|revoke|run as admin\w*|elevate|end task|kill|terminate|stop service|"
    r"save|apply|merge|push|commit|deploy|move to|run|execute|call|join)\b")
#: Only these words make a plain OK / Yes / Continue consequential, when the dialog says them.
_PLAIN_YES = re.compile(r"(?i)^(?:&?ok|&?yes(?: to all)?|continue|proceed|next|finish|done)$")
_DIALOG_RISK = re.compile(
    r"(?i)\b(?:delet|remov|eras|overwrit|replac|permanent|uninstall|install|format|reset|discard|lose|lost|send|submit|"
    r"pay|purchas|restart|shut|administrator|changes to your|license|agreement|terms|already exists|cannot be undone)")
_SETTING_KINDS = {"CheckBox", "RadioButton", "Slider", "ComboBox", "Spinner"}
SETTINGS = {"systemsettings.exe", "control.exe", "mmc.exe", "regedit.exe", "taskmgr.exe", "sechealthui.exe",
            "systempropertiesadvanced.exe", "msconfig.exe", "rundll32.exe", "dfrgui.exe", "diskpart.exe"}
TERMINALS = {"windowsterminal.exe", "conhost.exe", "openconsole.exe", "wt.exe", "mintty.exe", "putty.exe", "cmd.exe"}
_TERMINAL_CLASSES = {"ConsoleWindowClass", "CASCADIA_HOSTING_WINDOW_CLASS", "mintty", "PuTTY"}
_EDITORS = {"code.exe", "cursor.exe", "devenv.exe", "pycharm64.exe", "idea64.exe"}
BROWSERS = {"msedge.exe", "chrome.exe", "firefox.exe", "brave.exe", "opera.exe", "vivaldi.exe"}
MESSENGERS = {"outlook.exe", "olk.exe", "hxoutlook.exe", "thunderbird.exe", "whatsapp.exe", "telegram.exe", "slack.exe",
              "teams.exe", "ms-teams.exe", "discord.exe", "signal.exe", "skype.exe", "zoom.exe", "claude.exe",
              "chatgpt.exe", "whatsapp.root.exe"}
#: Places where the secrets are. Looking is refused as well.
SECRET_APPS = {"consent.exe", "credentialuibroker.exe", "logonui.exe", "keepass.exe", "keepassxc.exe", "1password.exe",
               "bitwarden.exe", "lastpass.exe", "dashlane.exe", "nordpass.exe", "proton pass.exe", "authy desktop.exe"}
_ASK_KEYS = {
    "delete": "Delete removes what is selected", "shift+delete": "Shift+Delete removes it permanently",
    "ctrl+d": "Ctrl+D deletes the selection in some applications", "ctrl+s": "Ctrl+S saves over the file",
    "alt+f4": "Alt+F4 closes the application", "ctrl+w": "Ctrl+W closes the document or tab",
    "ctrl+x": "Ctrl+X removes the selection", "ctrl+enter": "Ctrl+Enter sends or submits in many applications",
    "win+r": "Win+R opens the Run box, which runs commands", "win+x": "Win+X opens the administration menu",
    "ctrl+shift+enter": "this starts a program as administrator", "ctrl+shift+delete": "this clears browsing data",
    "ctrl+p": "Ctrl+P prints", "ctrl+shift+esc": "this opens Task Manager"}
_REFUSE_KEYS = {"ctrl+alt+delete": "Windows reserves it for the user", "win+l": "it locks the computer"}


def normal_keys(combo: str) -> str:
    alias = {"control": "ctrl", "del": "delete", "return": "enter", "windows": "win", "escape": "esc"}
    parts = [alias.get(p, p) for p in combo.lower().replace(" ", "").split("+") if p]
    order = ["ctrl", "shift", "alt", "win"]
    return "+".join([m for m in order if m in parts] + [p for p in parts if p not in order])


def proc(w: Window | None) -> str:
    return (w.process if w else "").lower()


def is_keypad(w: Window, text: str = "") -> bool:
    """Calculator takes keys without having a text field. Only for what can be calculated."""
    title = w.title.lower() if proc(w) == "applicationframehost.exe" else ""
    return (proc(w) in ("calculatorapp.exe", "calc.exe", "win32calc.exe") or title == "calculator") \
        and not re.search(r"[^\d+\-*/=.,()% ]", text)


def is_terminal(w: Window, e: Element | None = None) -> bool:
    """A command line: by the window, not by the program (PowerShell can also show ordinary windows)."""
    if w.cls in _TERMINAL_CLASSES or proc(w) in TERMINALS:
        return True
    return proc(w) in _EDITORS and e is not None and bool(re.search(r"(?i)terminal|xterm|console", e.name + e.cls))


def window(w: Window, own: bool) -> tuple[str, str]:
    """May this window be touched at all?"""
    if own:
        return REFUSE, "this is Jarvis's own window: Jarvis may not press its own buttons or approve its own requests"
    if proc(w) in SECRET_APPS:
        return REFUSE, f"{w.process} holds passwords or sign-in prompts; only the user may use it"
    return CONTROL, ""


def press(e: Element | None, w: Window, dialog_text: str = "") -> tuple[str, str]:
    """Pressing / toggling / choosing a control, by button press or by mouse."""
    if e is None:
        return ASK, "it is not known what is at this place (no accessible control there)"
    name = " ".join(e.name.split())
    if e.password:
        return REFUSE, "this is a password field; only the user may fill it"
    if proc(w) in SETTINGS and (e.kind in _SETTING_KINDS or "toggle" in e.can or e.kind == "Button"
                                and _CONSEQUENTIAL.search(name)):
        return ASK, f"this changes a system setting ('{name[:60]}')"
    pressable = e.kind in ("Button", "SplitButton", "MenuItem", "Link", "ListItem", "Custom", "Image", "Text",
                           "TreeItem", "Control", "Group", "Pane")
    if e.kind in ("ListItem", "TreeItem", "Text", "Group", "Pane", "Image"):
        # The name of a file, a message or a paragraph, not a command. Only a short command-like one counts.
        pressable = len(name) <= 30
    if pressable and _CONSEQUENTIAL.search(name):
        return ASK, f"'{name[:60]}' may have an effect that cannot be taken back"
    if _PLAIN_YES.match(name.replace("&", "")) and _DIALOG_RISK.search(dialog_text):
        return ASK, f"'{name}' answers a dialog that says: {' '.join(dialog_text.split())[:160]}"
    if not name and not e.aid and e.kind in ("Button", "Custom", "Image", "Pane", "Control"):
        return ASK, "this control has no name, so its effect is not known"
    return CONTROL, ""


def text_input(text: str, w: Window, e: Element | None) -> tuple[str, str]:
    if e is not None and e.password:
        return REFUSE, "this is a password field; only the user may fill it"
    if is_terminal(w, e):
        return ASK, f"this is typed into a command line: {text.strip()[:300]}"
    if w.cls == "#32770" and re.match(r"(?i)run$", w.title.strip()):
        return ASK, f"this is typed into the Windows Run box: {text.strip()[:300]}"
    if "\n" in text.rstrip("\n") + ("\n" if text.endswith("\n") else "") and proc(w) in BROWSERS | MESSENGERS:
        return ASK, "the text contains Enter, which can send a message or submit a form here"
    if proc(w) in SETTINGS:
        return ASK, "this enters a value in a system tool"
    return CONTROL, ""


def shortcut(combo: str, w: Window, e: Element | None, dialog_text: str = "") -> tuple[str, str]:
    c = normal_keys(combo)
    if c in _REFUSE_KEYS:
        return REFUSE, f"{combo}: {_REFUSE_KEYS[c]}"
    if c == "delete" and e is not None and e.kind in ("Edit", "Document"):
        return CONTROL, ""                    # one character in a text
    if c == "ctrl+x" and proc(w) != "explorer.exe":
        return CONTROL, ""
    if c in _ASK_KEYS:
        return ASK, _ASK_KEYS[c]
    last = c.split("+")[-1]
    if last in ("enter", "space", "y") and c in ("enter", "space", "y", "alt+y"):
        if is_terminal(w, e):
            return ASK, "Enter runs what is on the command line" if last == "enter" else "this answers a command line"
        if last == "enter" and proc(w) in BROWSERS | MESSENGERS:
            return ASK, "Enter can send a message or submit a form here"
        if e is not None and e.kind not in ("Edit", "Document"):
            return press(e, w, dialog_text)
        if _DIALOG_RISK.search(dialog_text):
            return ASK, f"this answers a dialog that says: {' '.join(dialog_text.split())[:160]}"
    if c == "ctrl+v":
        if is_terminal(w, e):
            return ASK, "this pastes the clipboard into a command line"
        if proc(w) == "explorer.exe":
            return ASK, "this copies or moves files"
    return CONTROL, ""


def is_own(w: Window) -> bool:
    """Jarvis's own window: its process family, its console, or the desktop app's browser window."""
    from . import win32
    console = win32.k.GetConsoleWindow()
    if console and int(win32.u.GetAncestor(console, 2) or 0) == w.hwnd:
        return True
    if re.search(r"(?i)\bjarvis\b", w.title) and proc(w) in BROWSERS | {"jarvis.exe", "jarvisdesktop.exe", "python.exe", "pythonw.exe",
                                                                       "msedgewebview2.exe"}:
        return True
    return w.pid in win32.ancestors()
