"""One desktop session per agent: look, act, look again, and keep an honest record.

Every action goes through `act()`:
    target -> policy -> approval -> window in front -> act -> look again -> compare -> record
`attempted`, `executed` and `verified` are different things here and are recorded
separately. Nothing is called verified because a function returned without error.
"""
from __future__ import annotations

import itertools
import json
import re
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

from . import apps, policy, uia, win32
from .win32 import ControlError, Shot, Window

#: A window smaller than this (pixels) is read as a dialog.
SMALL_WINDOW = 420_000
VERIFIED, CHANGED, NO_EFFECT, FAILED = "verified", "changed", "no visible effect", "failed"


@dataclass
class Record:
    """One action, for the timeline and the history file. Typed text is never stored."""
    id: int
    time: str
    objective: str
    action: str
    target: str
    expected: str
    execution: str = "attempted"          # attempted | executed | refused | declined | failed | stopped
    verification: str = "not checked"
    detail: str = ""
    seconds: float = 0.0


@dataclass
class Look:
    """What a window looked like at one moment."""
    front: int
    handles: frozenset
    title: str
    items: tuple
    shot: Shot | None
    text: str


def control_home(config) -> Path:
    custom = str(config.get("control_data_dir") or "").strip()
    if custom:
        return Path(custom).expanduser()
    from ..config import user_config_dir
    return Path(user_config_dir()) / "control"


def model_is_local(config, provider=None) -> bool:
    """Screen contents may only go to a model on this machine."""
    kind = str(config.get("provider") or "local").lower()
    if kind in ("local", "llamacpp", "scripted"):
        return True
    url = str(getattr(provider, "base_url", "") or config.get("base_url") or "")
    host = (urlsplit(url if "//" in url else "//" + url).hostname or "").lower()
    return host in ("localhost", "127.0.0.1", "::1")


def without_record(text: str) -> str:
    """The model's answer without an action record it wrote itself."""
    return re.sub(r"(?s)\s*(?:---\s*)?\*\*Desktop actions\*\*.*\Z", "", text)


class DesktopSession:
    def __init__(self, config, console: Any = None, agent: Any = None) -> None:
        self.config = config
        self.console = console
        self.agent = agent
        self.home = control_home(config)
        self.records: list[Record] = []            # this turn
        self.elements: dict[int, uia.Element] = {}
        self.listed: int = 0                       # window the element numbers belong to
        self.shots: dict[int, Shot] = {}
        self.granted: set[str] = set()             # applications allowed for this task
        self.granted_always: set[str] = set()      # ... for the session
        self.screen_read = False                   # screen content reached the model in this turn
        self.workflow: str = ""
        self._ids = itertools.count(1)
        self._shot_ids = itertools.count(1)
        self._failures: dict[str, int] = {}
        self.opened: set[int] = set()              # windows Jarvis opened itself
        self._recent: deque = deque(maxlen=60)
        self.workflows: deque = deque(maxlen=20)   # finished and failed ones
        self._lock = threading.Lock()

    # -- turn and stop ---------------------------------------------------------------

    def begin_turn(self) -> None:
        self.records = []
        self.granted = set()
        self.screen_read = False
        self._failures = {}
        self.workflow = ""

    def tick(self) -> None:
        """Pause holds here; Cancel ends the action here. Called many times a second while working."""
        ctl = getattr(self.console, "control", None)
        if ctl is None:
            return
        if ctl.paused:
            self._emit(state="paused")
            ctl.hold()
            self._emit(state="working")
        if ctl.cancel.is_set():
            raise KeyboardInterrupt

    def sleep(self, seconds: float) -> None:
        end = time.monotonic() + seconds
        while True:
            self.tick()
            left = end - time.monotonic()
            if left <= 0:
                return
            time.sleep(min(0.05, left))

    # -- reporting -------------------------------------------------------------------

    def _emit(self, **data: Any) -> None:
        emit = getattr(self.console, "emit", None)
        if callable(emit):
            try:
                emit("control", **data)
            except Exception:
                pass

    def _publish(self, rec: Record, state: str) -> None:
        self._emit(state=state, record=asdict(rec))

    def _store(self, rec: Record) -> None:
        with self._lock:
            self.records.append(rec)
            self._recent.append(rec)
        try:
            self.home.mkdir(parents=True, exist_ok=True)
            f = self.home / "history.jsonl"
            if f.exists() and f.stat().st_size > 2_000_000:
                f.replace(self.home / "history.old.jsonl")
            with f.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(asdict(rec), ensure_ascii=False) + "\n")
        except OSError:
            pass

    def panel(self) -> dict[str, Any]:
        """What the desktop panel shows when it is opened."""
        return {"actions": [asdict(r) for r in self._recent], "workflows": list(self.workflows)}

    def summary(self) -> str:
        """The actions of this turn, written by Jarvis and not by the model."""
        if not self.records:
            return ""
        n = len(self.records)
        ok = sum(r.verification == VERIFIED for r in self.records)
        out = [f"\n---\n\n**Desktop actions** ({n}; {ok} verified)"]
        for r in self.records[-12:]:
            why = "" if r.verification == VERIFIED or not r.detail else f" - {r.detail[:160]}"
            state = r.verification if r.execution == "executed" else f"{r.execution}, not done"
            out.append(f"- {r.action}: **{state}**{why}")
        return "\n".join(out)

    # -- looking ---------------------------------------------------------------------

    def find_window(self, what: Any = "") -> Window:
        """A window by handle, title or application name; the active one by default."""
        win32.dpi_aware()
        if what in ("", None, 0):
            w = win32.foreground()
            if w is None:
                raise ControlError("no window is active")
            return w
        if isinstance(what, int) or str(what).isdigit():
            w = win32.window(int(what))
            if w is None:
                raise ControlError(f"window {what} no longer exists")
            return w
        name = str(what).strip()
        wins = win32.windows()
        exact = [w for w in wins if w.title.lower() == name.lower()]
        found = exact or [w for w in wins if apps.matches(w, name)]
        if not found:
            names = "; ".join(w.label()[:60] for w in wins[:8]) or "none"
            raise ControlError(f"no open window matches '{name}'. Open windows: {names}")
        return found[0]                            # front to back: the most recently used

    def check_readable(self, w: Window) -> None:
        level, why = policy.window(w, False)
        if level == policy.REFUSE:
            raise ControlError(why)

    def list_elements(self, w: Window, limit: int = 400) -> tuple[list[uia.Element], bool]:
        self.check_readable(w)
        els, full = uia.tree(w.hwnd, limit=limit, tick=self.tick)
        self.elements = {e.ref: e for e in els}
        self.listed = w.hwnd
        return els, full

    def shoot(self, w: Window | None = None, *, monitor: int = 0, max_side: int = 1600) -> tuple[int, Shot, Path]:
        """Capture a window or the screen, keep it for the panel, and number it."""
        if w is not None:
            self.check_readable(w)
            if w.minimized:
                raise ControlError(f"{w.label()} is minimized, so it has no picture; switch to it first")
            shot = win32.capture(w.left, w.top, w.width, w.height, hwnd=w.hwnd, max_side=max_side)
        else:
            for x in win32.windows():
                if not x.minimized:
                    self.check_readable(x)
            mons = win32.monitors()
            if monitor:
                if not 1 <= monitor <= len(mons):
                    raise ControlError(f"there is no monitor {monitor}; this computer has {len(mons)}")
                m = mons[monitor - 1]
                box = (m.left, m.top, m.width, m.height)
            else:
                l, t, r, b = win32.virtual_screen()
                box = (l, t, r - l, b - t)
            shot = win32.capture(*box, max_side=max_side)
        n = next(self._shot_ids)
        self.shots[n] = shot
        for old in sorted(self.shots)[:-4]:
            del self.shots[old]
        folder = self.home / "shots"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / f"shot-{time.strftime('%H%M%S')}-{n}.png"
        path.write_bytes(shot.png)
        for old in sorted(folder.glob("shot-*.png"), key=lambda p: p.stat().st_mtime)[:-8]:
            old.unlink(missing_ok=True)          # the last few only: pictures of the screen are private
        self._emit(state="looking", shot=path.name, window=w.label() if w else "whole screen")
        return n, shot, path

    def _show(self, w: Window) -> None:
        """The window after an action, for the desktop panel only. It stays on this computer."""
        if not callable(getattr(self.console, "emit", None)):
            return
        try:
            now = win32.window(w.hwnd)
            if now is not None and not now.minimized:
                self.shoot(now, max_side=1000)
        except (ControlError, OSError):
            pass

    def look(self, hwnd: int) -> Look:
        w = win32.window(hwnd)
        front = int(win32.u.GetForegroundWindow() or 0)
        handles = frozenset(x.hwnd for x in win32.windows())
        if w is None:
            return Look(front, handles, "", (), None, "")
        items, words = [], [w.title]
        try:
            els, _ = uia.tree(hwnd, limit=220, seconds=1.2, tick=self.tick)
            for e in els:
                items.append((e.kind, e.name, e.value, e.toggle, e.selected, e.expand, e.enabled, e.focused))
                words += [e.name, e.value]
        except ControlError:
            pass
        shot = None
        if not w.minimized and w.width > 0 and w.height > 0:
            try:
                shot = win32.capture(w.left, w.top, w.width, w.height, hwnd=hwnd, png=False)
            except ControlError:
                pass
        return Look(front, handles, w.title, tuple(items), shot, "\n".join(x for x in words if x))

    @staticmethod
    def difference(a: Look, b: Look) -> str:
        """What changed between two looks, in words; '' when nothing did."""
        out = []
        new = b.handles - a.handles
        if new:
            names = [w.label() for w in (win32.window(h) for h in new) if w]
            out.append("a new window opened: " + "; ".join(names)[:160])
        if a.handles - b.handles:
            out.append("a window closed")
        if a.title != b.title and b.title:
            out.append(f"the title is now '{b.title[:80]}'")
        if a.front != b.front and not new:
            w = win32.window(b.front)
            out.append(f"the active window is now {w.label()[:80] if w else 'another one'}")
        # Focus alone is not a result worth reporting as an effect.
        bare = lambda items: [i[:7] for i in items]  # noqa: E731
        if bare(a.items) != bare(b.items):
            old, now = set(bare(a.items)), set(bare(b.items))
            fresh = [f"{i[0]} '{(i[1] or i[2])[:40]}'" for i in bare(b.items) if i not in old and (i[1] or i[2])][:3]
            out.append("controls changed" + (": " + ", ".join(fresh) if fresh else "") if old != now
                       else "controls were reordered")
        if not out and a.shot and b.shot:
            share = win32.changed(a.shot, b.shot)
            if share > 0.004:
                out.append(f"{share:.0%} of the picture changed")
        return "; ".join(out)

    # -- asking ------------------------------------------------------------------------

    def permit(self, tool, args: dict, level: str, reason: str, w: Window | None, what: str) -> None:
        """Raise unless this may be done. Consequential actions are asked every time, in every mode."""
        if level == policy.REFUSE:
            raise Refused(reason)
        perms = getattr(self.agent, "permissions", None)
        mode = getattr(perms, "mode", "default")
        if mode == "plan":
            raise Refused("plan mode is read-only")
        app = policy.proc(w) if w else ""
        if level == policy.CONTROL:
            if not app or app in self.granted or app in self.granted_always or mode == "yolo":
                return
            question = f"Let Jarvis use {w.process} (window '{w.title[:80]}') for this task?"
        else:
            question = f"{what} - {reason}"
        asker = getattr(perms, "asker", None)
        if asker is None:
            raise Declined("this needs the user's approval, and no one is there to approve it")
        from ..tools.base import CAUTIOUS, DANGEROUS
        risk = DANGEROUS if level == policy.ASK else CAUTIOUS
        shown = {**args, "approval": question}
        self._emit(state="waiting for approval")
        try:
            answer = asker(tool, shown, risk, f"DESKTOP: {question}")
        except TypeError:
            answer = asker(tool, shown, risk)
        if answer not in ("yes", "always"):
            raise Declined("the user declined this action")
        if app:
            self.granted.add(app)
            if answer == "always" and level == policy.CONTROL:
                self.granted_always.add(app)

    # -- acting --------------------------------------------------------------------------

    def guard(self, w: Window, *, activate: bool = True) -> Window:
        """The window still exists, may be used, and is in front."""
        win32.check_desktop()
        now = win32.window(w.hwnd)
        if now is None:
            raise ControlError(f"the window {w.label()} is gone")
        level, why = policy.window(now, policy.is_own(now))
        if level == policy.REFUSE:
            raise Refused(why)
        if now.hung:
            raise ControlError(f"{now.label()} is not responding")
        if win32.is_elevated(now.pid) is not False and not win32.is_elevated():
            raise Refused(f"{now.process} runs as administrator. Windows does not let Jarvis control it, "
                          "and Jarvis does not work around that")
        if activate and not win32.activate(now.hwnd):
            front = win32.foreground()
            raise ControlError(f"{now.label()} could not be brought to the front"
                               + (f"; {front.label()} stays active" if front else ""))
        return win32.window(w.hwnd) or now

    def still_front(self, w: Window) -> None:
        """Between two pieces of input: Stop, and has the focus been taken away?"""
        self.tick()
        front = win32.foreground()
        if front is None or front.hwnd != w.hwnd and front.pid != w.pid:
            raise ControlError("stopped: another window took the focus"
                               + (f" ({front.label()[:80]})" if front else "") + ", so the input would have gone there")

    def dialog_text(self, w: Window) -> str:
        """The words of a small dialog window: they decide what its OK button means."""
        if not (w.owner or w.cls == "#32770" or w.width * w.height < SMALL_WINDOW):
            # A dialog drawn inside its application window.
            try:
                els, _ = uia.tree(w.hwnd, limit=300, seconds=1.5, tick=self.tick)
            except ControlError:
                return ""
            for i, e in enumerate(els):
                if e.kind == "Window" and e.depth > 0:
                    inner = [e.name]
                    for x in els[i + 1:]:
                        if x.depth <= e.depth:
                            break
                        inner.append(x.name)
                    return " ".join(t for t in inner if t)[:1500]
            return ""
        try:
            els, _ = uia.tree(w.hwnd, limit=120, seconds=1.5, tick=self.tick)
        except ControlError:
            els = []
        words = [e.name for e in els if e.depth and e.name and e.kind in ("Text", "Window", "Pane", "Button", "Document")]
        return " ".join([w.title, *(words or win32.child_texts(w.hwnd))])[:1500]

    def act(self, tool, args: dict, *, action: str, w: Window | None, do: Callable[[Window | None], Any],
            level: str = policy.CONTROL, reason: str = "", expect: str | None = "", objective: str | None = "",
            check: Callable[[Look | None, Look | None], tuple[str, str] | None] | None = None,
            activate: bool = True, settle: float = 2.5) -> Record:
        """Run one action and find out what it did. Never raises for an action that merely failed."""
        limit = int(self.config.get("control_max_actions", 40) or 40)
        expect, objective = str(expect or ""), str(objective or "")
        rec = Record(next(self._ids), time.strftime("%Y-%m-%d %H:%M:%S"),
                     (objective or self.workflow or "").strip()[:200], action[:200], w.label()[:160] if w else "",
                     (expect or "").strip()[:200])
        started = time.monotonic()
        key = f"{action}|{w.hwnd if w else 0}"
        try:
            self.tick()
            if len(self.records) >= limit:
                raise Refused(f"the limit of {limit} desktop actions for one request is reached; report to the user")
            if self._failures.get(key, 0) >= 2:
                raise Refused("this same action already failed twice in this task. Look at the screen and choose "
                              "another way, or tell the user")
            self._publish(rec, "working")
            if w is not None:
                w = self.guard(w, activate=False)
            self.permit(tool, args, level, reason, w, action)
            before = None
            if w is not None:
                # After the approval: answering it moved the focus to Jarvis's window.
                w = self.guard(w, activate=activate)
                before = self.look(w.hwnd)
            self.tick()
            note = do(w)
            rec.execution = "executed"
            if isinstance(note, str) and note:
                rec.detail = note
            rec.verification, why = self._verify(before, w, expect, check, settle)
            rec.detail = "; ".join(x for x in (rec.detail, why) if x)[:400]
        except Refused as exc:
            rec.execution, rec.verification, rec.detail = "refused", FAILED, str(exc)
        except Declined as exc:
            rec.execution, rec.verification, rec.detail = "declined", FAILED, str(exc)
        except ControlError as exc:
            if rec.execution == "attempted":
                rec.execution = "failed"
            rec.verification, rec.detail = FAILED, str(exc)
        except KeyboardInterrupt:
            rec.execution, rec.verification, rec.detail = "stopped", "not checked", "stopped by the user"
            win32.release_modifiers()
            raise
        except Exception as exc:  # a fault in Jarvis is reported as one, never as the user's decision
            rec.execution, rec.verification = "failed", FAILED
            rec.detail = f"internal error, it may have been done in part: {type(exc).__name__}: {exc}"[:400]
            win32.release_modifiers()
        finally:
            rec.seconds = round(time.monotonic() - started, 2)
            if rec.verification in (FAILED, NO_EFFECT) and rec.execution != "declined":
                self._failures[key] = self._failures.get(key, 0) + 1
            self._store(rec)
            self._publish(rec, "idle" if rec.verification == VERIFIED else rec.verification)
            if w is not None and rec.execution in ("executed", "failed"):
                self._show(w)
        return rec

    def _verify(self, before: Look | None, w: Window | None, expect: str, check, settle: float) -> tuple[str, str]:
        end = time.monotonic() + settle
        diff, result = "", None
        want = norm(expect)
        had = bool(want and before and want in norm(before.text))
        while True:
            self.sleep(0.12)
            after = self.look(w.hwnd) if w is not None else None
            diff = self.difference(before, after) if before and after else ""
            if check is not None:
                result = check(before, after)
                if result is not None and result[0] == VERIFIED and not want:
                    return result
            if want:
                seen = after.text if after else ""
                # What was expected may be in a new window (a dialog) instead.
                for h in (after.handles - before.handles) if before and after else ():
                    seen += "\n" + self.look(h).text
                if want in norm(seen) and (not had or diff):
                    return VERIFIED, f"'{expect[:80]}' is on the screen" + (
                        " (it was there before as well; other things changed)" if had else "")
            elif check is None and diff:
                return CHANGED, diff
            if time.monotonic() > end:
                break
        if want:
            return (CHANGED if diff else NO_EFFECT), f"'{expect[:80]}' did not appear" + (f"; {diff}" if diff else "")
        if result is not None:
            return result
        return (CHANGED, diff) if diff else (NO_EFFECT, "nothing on the window changed")


class Refused(ControlError):
    pass


class Declined(ControlError):
    pass


def norm(s: str) -> str:
    # Some controls put zero-width characters into their text.
    return re.sub(r"\s+", " ", re.sub("[\u200b-\u200f\u2060\ufeff&]", "", s or "")).strip().lower()


def for_agent(agent) -> DesktopSession:
    """The agent's desktop session (subagents share their parent's)."""
    s = getattr(agent, "_desktop_session", None)
    if s is None:
        parent = getattr(agent, "web_parent", None)
        s = getattr(parent, "_desktop_session", None) if parent is not None else None
        if s is None:
            s = DesktopSession(agent.config, getattr(agent, "console", None), agent)
        agent._desktop_session = s
    return s
