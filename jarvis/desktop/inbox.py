"""Messages the user writes while Jarvis is working: what each one is, and where it waits.

Decided by plain rules, at once and without the model, so a click on Send never waits for a busy GPU. The kinds:

* cancel, pause, resume  - acted on immediately
* progress               - "how far are you?": answered from the recorded state, the task is not disturbed
* correction, instruction, question - given to the running task between two steps, never during one
* new_task               - something independent: runs on its own after the current task, with its own request
* later                  - "when you are done, ...": runs after the current task, in the same context

A message the rules cannot place becomes an instruction: the model sees it with the task and can judge. The window shows
where each message went, and the user can move it or take it back while it waits.
"""
from __future__ import annotations

import itertools
import re
import threading
import time
from typing import Any

CANCEL, PAUSE, RESUME, PROGRESS = "cancel", "pause", "resume", "progress"
CORRECTION, INSTRUCTION, QUESTION, NEW_TASK, LATER = "correction", "instruction", "question", "new_task", "later"

_WHAT = r"(?:\s+(?:it|that|this|now|please|everything|all|working|immediately|right now|for now|here|a (?:moment|minute|second)|" \
        r"(?:the |your |this |current )*(?:task|work|job|run)))*"
_CANCEL = re.compile(rf"(?:please )?(?:stop|cancel|abort|halt|quit|never ?mind|forget it){_WHAT}", re.I)
_PAUSE = re.compile(rf"(?:please )?(?:pause|wait|hold on|hang on){_WHAT}", re.I)
_RESUME = re.compile(rf"(?:please |ok(?:ay)?,? )?(?:resume|unpause|go on|carry on|continue|keep going|go ahead|proceed){_WHAT}", re.I)
_PROGRESS = re.compile(
    r"\bhow (?:far|is it going|are (?:you|things) (?:doing|going)|long (?:(?:will|does|is|do) (?:it|this|that|you|the (?:task|work))|until|left|more)|much (?:is |more |longer|is left|time))"
    r"|\bwhat (?:are you (?:doing|working on)|have you (?:done|finished)|step|is (?:the (?:status|progress)|left|done)|did you (?:do|finish) so far)"
    r"|\bwhat'?s (?:the (?:status|progress)|left|done|happening|going on|taking)"
    r"|\bare you (?:done|still|stuck|finished|there|working|nearly|almost)|\bis it (?:done|ready|finished)|\bany (?:progress|update)"
    r"|^(?:status|progress|update|eta)\b", re.I)
_NEW = re.compile(r"^(?:(?:a )?(?:new|separate|another|different|unrelated|next) (?:task|question|topic|request|job)\b|separately\b|"
                  r"(?:by the way|btw|unrelated)\b)", re.I)
_LATER = re.compile(r"^(?:(?:when|once|as soon as) (?:you(?:'re| are| have)?|it(?:'s| is)?|this(?: is)?|that(?: is)?|the (?:current )?task(?: is)?|everything(?: is)?)"
                    r"\s*(?:all |fully )?(?:done|finished|finish|complete[d]?|ready|through)|after (?:this|that|you(?:'re| are)? (?:done|finish\w*)|"
                    r"the (?:current )?task)|afterwards?\b)", re.I)
_CORRECTION = re.compile(r"^(?:no\b|nope\b|not\b|don'?t\b|do not\b|stop \w+ing\b|instead\b|actually\b|wrong\b|rather\b|wait\b|"
                         r"correction\b|i (?:meant|said|asked)\b|that'?s (?:wrong|not)\b|that is (?:wrong|not)\b)"
                         r"|\binstead\b|\bi meant\b|\brather than\b|\bshould(?:n'?t| not) be\b", re.I)
_MAKES = re.compile(r"^(?:please |can you |could you |now )*(?:write|create|make|build|develop|generate|draw|design|find|search|research|"
                    r"look up|calculate|solve|explain|tell me|summari[sz]e|translate|open|list|show|compare|plan|play|give me|who|what|when|"
                    r"where|why|how|which|is|are|does|do|did|can|could)\b", re.I)
_POINTS_AT_IT = re.compile(r"\b(?:it|its|this|that|these|those|them|they|also|too|as well|same|above|instead|both|you|your|the (?:code|program|"
                           r"script|project|file|files|report|result|results|output|test|tests|graph|graphs|plot|plots|answer|task|app|page))\b", re.I)
_WORD = re.compile(r"[A-Za-z_][\w.]{3,}")
_COMMON = {"with", "from", "that", "this", "then", "have", "will", "please", "write", "create", "make", "build", "what", "when",
           "where", "which", "should", "could", "would", "about", "into", "using", "used", "also", "more", "each", "every", "your",
           "jarvis", "explain", "show", "find", "generate", "give", "tell", "file", "files", "does", "there", "their", "project"}


def _words(text: str) -> set[str]:
    return {w.lower().rstrip("s.") for w in _WORD.findall(text or "")} - _COMMON


def classify(text: str, task: str = "", files: list[str] | None = None, paused: bool = False) -> str:
    """What a message written during `task` is. `files` are the files the task has touched."""
    said = " ".join((text or "").split()).strip()
    bare = said.strip(" .!?")
    if _CANCEL.fullmatch(bare):
        return CANCEL
    if _RESUME.fullmatch(bare):
        return RESUME
    if _PAUSE.fullmatch(bare):
        return PAUSE
    if _LATER.search(said):
        return LATER
    if _NEW.search(said):
        return NEW_TASK
    if len(said.split()) <= 14 and _PROGRESS.search(said):
        return PROGRESS
    if _CORRECTION.search(said):
        return CORRECTION
    related = bool(_words(said) & (_words(task) | _words(" ".join(files or [])))) or bool(_POINTS_AT_IT.search(said))
    if not related and _MAKES.match(said) and len(said.split()) >= 4:
        return NEW_TASK
    return QUESTION if said.endswith("?") else INSTRUCTION


#: What the window says about a waiting message.
WHERE = {CORRECTION: "changes the running task at its next step", INSTRUCTION: "joins the running task at its next step",
         QUESTION: "is answered at the next step", NEW_TASK: "runs as its own task afterwards",
         LATER: "runs when the current task is done"}
NOW = (CORRECTION, INSTRUCTION, QUESTION)


class Inbox:
    """The waiting messages, in the order they were written. Every change is reported through `publish`."""

    def __init__(self, publish) -> None:
        self._publish = publish
        self._lock = threading.Lock()
        self._ids = itertools.count(1)
        self._items: list[dict[str, Any]] = []
        self.held = False                  # after a cancel nothing starts by itself

    def _tell(self, item: dict[str, Any]) -> None:
        self._publish("queue", id=item["id"], text=item["text"], kind=item["kind"], state=item["state"],
                      where=WHERE.get(item["kind"], ""), at=item["at"], attachments=item["attachments"], items=self.waiting())

    def add(self, text: str, kind: str, attachments: list[dict[str, Any]] | None = None) -> dict[str, Any]:
        item = {"id": f"q{int(time.time() * 1000):x}-{next(self._ids)}", "text": text, "kind": kind, "state": "queued",
                "at": time.time(), "attachments": attachments or []}
        with self._lock:
            self._items.append(item)
        self._tell(item)
        return item

    def waiting(self) -> list[dict[str, Any]]:
        with self._lock:
            return [{"id": i["id"], "text": i["text"], "kind": i["kind"], "state": i["state"], "at": i["at"],
                     "where": "waits: press Start to run it" if self.held and i["kind"] not in NOW else WHERE.get(i["kind"], ""),
                     "attachments": [a.get("name") for a in i["attachments"]]} for i in self._items]

    def take(self, kinds: tuple[str, ...], limit: int | None = None) -> list[dict[str, Any]]:
        """Remove and return the waiting messages of these kinds, oldest first."""
        with self._lock:
            out = [i for i in self._items if i["kind"] in kinds][:limit]
            self._items = [i for i in self._items if i not in out]
        for item in out:
            item["state"] = "processing"
            self._tell(item)
        return out

    def change(self, item_id: str, kind: str | None) -> dict[str, Any] | None:
        """Move a waiting message to another kind, or remove it (None). Returns it, or None if it is no longer waiting."""
        with self._lock:
            item = next((i for i in self._items if i["id"] == item_id), None)
            if item is None:
                return None
            if kind is None:
                self._items.remove(item)
                item["state"] = "removed"
            else:
                item["kind"] = kind
        self._tell(item)
        return item

    def restore(self, items: list[dict[str, Any]]) -> None:
        """The messages that were still waiting when this conversation was last open. They start only when the user says so."""
        with self._lock:
            self._items = [{"id": str(i.get("id")), "text": str(i.get("text") or ""), "state": "queued", "at": i.get("at") or 0,
                            "kind": LATER if i.get("kind") in NOW else str(i.get("kind") or LATER),
                            "attachments": [a for a in i.get("attachments") or [] if isinstance(a, dict)]} for i in items]
            self.held = bool(self._items)

    def hold(self) -> None:
        """The task was cancelled: what was meant for it, and what comes after it, waits for the user."""
        with self._lock:
            for i in self._items:
                if i["kind"] in NOW:
                    i["kind"] = LATER
            self.held = bool(self._items)
