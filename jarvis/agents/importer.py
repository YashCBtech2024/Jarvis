"""Reading memory exports and conversation histories the user downloaded from a provider, or wrote down.

Everything here reads a file the user chose. Nothing is fetched: OpenAI, Anthropic and Google offer no official way for
another program to read the memory of a ChatGPT, Claude or Gemini account (checked 2026-12-21), so none is attempted.

The providers document that these exports exist but not the fields inside them, so each reader takes what it recognises
and reports what it could not use. A file is recognised by its content, not its name.
"""
from __future__ import annotations

import hashlib
import json
import re
import zipfile
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Iterator

MAX_FILE = 600 * 1024 * 1024             # one member of an export, unpacked
MAX_TOTAL = 2 * 1024 * 1024 * 1024
PROVIDERS = ("openai", "anthropic", "gemini", "custom")


class ImportProblem(ValueError):
    """The file cannot be used; the text says why."""


@dataclass
class Found:
    category: str
    content: str
    original: str = ""
    said: str = ""                       # the date it carries, as YYYY-MM-DD
    conversation: str = ""
    note: str = ""
    project: str = ""


@dataclass
class Result:
    provider: str
    kind: str                            # a key of memory.KINDS
    items: list[Found] = field(default_factory=list)
    conversations: int = 0
    notes: list[str] = field(default_factory=list)


def file_hash(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def read(path: Path, name: str, provider: str = "") -> list[Result]:
    """What a file holds. `provider`, when the user named one, is used for files that do not show their origin."""
    out: list[Result] = []
    skipped: list[str] = []
    for member, data in _members(path, name):
        got = _one(member, data, provider)
        if got is None:
            skipped.append(member)
        else:
            out.extend(got)
    merged: dict[tuple[str, str], Result] = {}
    for r in out:
        m = merged.setdefault((r.provider, r.kind), Result(r.provider, r.kind))
        m.items += r.items
        m.conversations += r.conversations
        m.notes += [n for n in r.notes if n not in m.notes]
    results = [r for r in merged.values() if r.items or r.conversations]
    if not results:
        notes = [n for r in merged.values() for n in r.notes]
        raise ImportProblem(notes[0] if notes else "No memories or conversations were recognised in this file. Supported are the exports of "
                            "ChatGPT, Claude and Gemini (.zip or .json), and text, Markdown or JSON lists.")
    if skipped:
        results[0].notes.append(f"{len(skipped)} other file(s) in the export were not used, for example {', '.join(skipped[:3])}.")
    return results


# -- files ------------------------------------------------------------------------------------------


def _members(path: Path, name: str) -> Iterator[tuple[str, bytes]]:
    if not zipfile.is_zipfile(path):
        if path.stat().st_size > MAX_FILE:
            raise ImportProblem("This file is too large to import (600 MB at most).")
        yield name, path.read_bytes()
        return
    total = 0
    try:
        with zipfile.ZipFile(path) as z:
            for info in z.infolist():
                if info.is_dir() or not re.search(r"\.(json|md|markdown|txt|html?)$", info.filename, re.I):
                    continue
                if info.flag_bits & 1:
                    raise ImportProblem("This archive is protected with a password. Unpack it first.")
                total += info.file_size
                if info.file_size > MAX_FILE or total > MAX_TOTAL:
                    raise ImportProblem("This archive is too large to import.")
                with z.open(info) as fh:                      # read into memory; nothing is unpacked to disk
                    data = fh.read(info.file_size + 1)
                yield info.filename, data
    except (zipfile.BadZipFile, zlib.error, EOFError, NotImplementedError, OSError) as exc:
        raise ImportProblem(f"The archive is damaged or of an unknown kind ({type(exc).__name__}).") from None


def _one(member: str, data: bytes, provider: str) -> list[Result] | None:
    """The contents of one file, or None when it is something else."""
    base = member.replace("\\", "/").rsplit("/", 1)[-1].lower()
    text = data.decode("utf-8-sig", errors="replace")
    if base.endswith((".html", ".htm")):
        if "Prompted" in text and "Gemini Apps" in text:
            return [_gemini_html(text)]
        return None
    if base.endswith(".json") or text.lstrip()[:1] in ("[", "{"):
        try:
            obj = json.loads(text)
        except (ValueError, RecursionError):
            if base.endswith(".json"):
                raise ImportProblem(f"{base} is not valid JSON; the download may be incomplete.") from None
        else:
            return _json(base, obj, provider)
    if base in ("readme.md", "readme.txt"):
        return None
    return [read_text(text, provider)]


def _json(base: str, obj: Any, provider: str) -> list[Result] | None:
    rows = obj if isinstance(obj, list) else obj.get("conversations") if isinstance(obj, dict) else None
    rows = [r for r in rows or [] if isinstance(r, dict)]
    if any("mapping" in r for r in rows):
        return _chatgpt(rows)
    if any("chat_messages" in r for r in rows):
        return [_claude_chats(rows)]
    if any(r.get("header") == "Gemini Apps" or "Gemini Apps" in (r.get("products") or []) for r in rows):
        return [_gemini(rows)]
    if any("conversations_memory" in r or "project_memories" in r for r in (rows or ([obj] if isinstance(obj, dict) else []))):
        return [_claude_memory(rows or [obj])]
    if any("prompt_template" in r for r in rows):
        return [_claude_projects(rows)]
    return _json_list(obj, provider)


# -- ChatGPT ----------------------------------------------------------------------------------------


def _chatgpt(rows: list[dict[str, Any]]) -> list[Result]:
    chats = Result("openai", "conversation_export")
    for c in rows:
        nodes = c.get("mapping")
        if not isinstance(nodes, dict):
            continue
        title, turns = str(c.get("title") or "Untitled"), []
        for m in _branch(nodes, c.get("current_node")):
            content, role = m.get("content") or {}, (m.get("author") or {}).get("role")
            when = day(m.get("create_time"))
            if content.get("content_type") == "user_editable_context":      # what the user wrote under "Custom instructions"
                for key in ("user_profile", "user_instructions"):
                    for line in _statements(_unwrap(str(content.get(key) or ""))):
                        chats.items.append(Found("instruction" if key == "user_instructions" else classify(line), line, line, when, title,
                                                 "from the custom instructions sent with this conversation"))
                continue
            text = "\n".join(p for p in content.get("parts") or [] if isinstance(p, str)).strip()
            if role == "assistant" and m.get("recipient") == "bio":
                for line in _statements(text):
                    chats.items.append(Found(classify(line), line, line, when, title,
                                             "ChatGPT saved this to its memory in this conversation; it may have changed or removed it since"))
            elif role in ("user", "assistant") and text and m.get("recipient") in (None, "all"):
                turns.append((role, text, when))
        _conversation(chats, title, turns, day(c.get("create_time")))
    return [chats]


def _branch(nodes: dict[str, Any], last: Any) -> list[dict[str, Any]]:
    """The messages of the branch the user ended on, oldest first. Edited-away versions are left out."""
    out, seen = [], set()
    if last not in nodes:
        last = max(nodes, key=lambda k: ((nodes[k] or {}).get("message") or {}).get("create_time") or 0, default=None)
    while last in nodes and last not in seen:
        seen.add(last)
        node = nodes[last] or {}
        if isinstance(node.get("message"), dict):
            out.append(node["message"])
        last = node.get("parent")
    return out[::-1]


def _unwrap(text: str) -> str:
    m = re.search(r"```\s*(.*?)\s*```", text, re.S)
    return m.group(1) if m else text


# -- Claude -----------------------------------------------------------------------------------------


def _claude_chats(rows: list[dict[str, Any]]) -> Result:
    r = Result("anthropic", "conversation_export")
    for c in rows:
        turns = []
        for m in c.get("chat_messages") or []:
            text = str(m.get("text") or "") or "\n".join(str(b.get("text") or "") for b in m.get("content") or []
                                                         if isinstance(b, dict) and b.get("type") == "text")
            if text.strip():
                turns.append(("user" if m.get("sender") == "human" else "assistant", text.strip(), day(m.get("created_at"))))
        _conversation(r, str(c.get("name") or "Untitled"), turns, day(c.get("created_at")))
    return r


def _claude_memory(rows: list[dict[str, Any]]) -> Result:
    r = Result("anthropic", "memory_export")
    for row in rows:
        texts = [("", row.get("conversations_memory"))]
        projects = row.get("project_memories")
        texts += [(str(k), v) for k, v in projects.items()] if isinstance(projects, dict) else []
        for project, text in texts:
            if isinstance(text, str):
                r.items += [_item(line, head, project=project) for head, line in _lines(text)]
    return r


def _claude_projects(rows: list[dict[str, Any]]) -> Result:
    r = Result("anthropic", "conversation_export")
    for p in rows:
        name, what = str(p.get("name") or "").strip(), str(p.get("description") or "").strip()
        if name and what:
            r.items.append(Found("project", f"Project {name}: {what}", what, day(p.get("created_at")), project=name))
        for line in _statements(str(p.get("prompt_template") or ""))[:40]:
            r.items.append(Found("instruction", line, line, day(p.get("updated_at")), note=f"from the instructions of the project {name}", project=name))
    return r


# -- Gemini (Google Takeout, "My Activity") -----------------------------------------------------------


class _Text(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag in ("p", "br", "li", "div", "h1", "h2", "h3", "h4", "tr"):
            self.parts.append("\n")

    def handle_data(self, data):
        self.parts.append(data)


def _plain(source: str) -> str:
    p = _Text()
    p.feed(source)
    return re.sub(r"\n\s*\n+", "\n", "".join(p.parts)).strip()


def _gemini(rows: list[dict[str, Any]]) -> Result:
    r = Result("gemini", "conversation_export")
    for row in sorted(rows, key=lambda x: str(x.get("time") or "")):
        title = str(row.get("title") or "")
        if not title.startswith("Prompted "):
            continue
        asked, when = title[len("Prompted "):].strip(), day(row.get("time"))
        answer = "\n".join(_plain(str(x.get("html") or "")) for x in row.get("safeHtmlItem") or [] if isinstance(x, dict))
        _conversation(r, asked[:80], [("user", asked, when)] + ([("assistant", answer, when)] if answer else []), when)
    if not r.conversations:
        r.notes.append("No Gemini prompts were found in this activity file.")
    return r


def _gemini_html(text: str) -> Result:
    r = Result("gemini", "conversation_export")
    r.notes.append("This is the HTML form of the Gemini activity, which cannot be read reliably. In Google Takeout choose \"My Activity\", then "
                   "\"Multiple formats\", and set the activity records to JSON.")
    return r


# -- lists written by hand or by an assistant that was asked for its memory -------------------------


def read_text(text: str, provider: str) -> Result:
    r = Result(provider if provider in PROVIDERS else "custom", "file")
    r.items = [_item(line, head) for head, line in _lines(text)]
    return r


def _json_list(obj: Any, provider: str) -> list[Result] | None:
    rows = obj if isinstance(obj, list) else next((obj[k] for k in ("memories", "items", "data") if isinstance(obj, dict) and isinstance(obj.get(k), list)), None)
    if rows is None:
        return None
    r = Result(provider if provider in PROVIDERS else "custom", "file")
    for row in rows:
        text = row if isinstance(row, str) else next((row[k] for k in ("content", "memory", "text", "value") if isinstance(row.get(k), str)), "") if isinstance(row, dict) else ""
        if text.strip():
            item = _item(text.strip(), str(row.get("category") or "") if isinstance(row, dict) else "")
            if isinstance(row, dict):
                item.said = item.said or day(row.get("created_at") or row.get("date") or row.get("updated_at"))
            r.items.append(item)
    return [r] if r.items else None


_DATED = re.compile(r"^\[(?P<d>[^\]]{4,30})\]\s*[-\u2013\u2014:]?\s*(?P<t>.+)$", re.S)


def _item(line: str, heading: str = "", project: str = "") -> Found:
    m = _DATED.match(line)
    said, text = (day(m["d"]), m["t"]) if m else ("", line)
    return Found(classify(text, heading), text, line, said, note=f"under the heading \"{heading}\"" if heading else "", project=project)


def _lines(text: str) -> Iterator[tuple[str, str]]:
    """(heading above it, statement) for every list entry or paragraph."""
    heading, buf = "", []

    def flush():
        joined = " ".join(buf).strip()
        buf.clear()
        return [(heading, joined)] if len(joined) > 3 else []

    for raw in _unwrap(text).splitlines():
        line = raw.strip()
        head = re.match(r"^#{1,6}\s+(.*)$|^\*\*([^*]+)\*\*:?$", line)
        bullet = re.match(r"^(?:[-*\u2022]|\d+[.)])\s+(.*)$", line)
        if not line or line == "---":
            yield from flush()
        elif head:
            yield from flush()
            heading = (head[1] or head[2]).strip(" :#*")
        elif bullet or _DATED.match(line):
            yield from flush()
            buf.append(bullet[1] if bullet else line)
        else:
            buf.append(line)
    yield from flush()


def _statements(text: str) -> list[str]:
    """One statement for every line that says something: how ChatGPT writes to its memory, and how instructions are typed."""
    out = (re.sub(r"^(?:[-*\u2022]|\d+[.)])\s+|^\[[^\]]{4,30}\][.\s:-]*|^#{1,6}\s+", "", line.strip()).strip() for line in text.splitlines())
    return [line for line in out if len(line) > 3]


# -- from conversations ------------------------------------------------------------------------------

#: Sentences in which people tell an assistant something that lasts. Only the user's own messages are searched.
_LASTING = re.compile(
    r"^(?:please )?(?:remember|note|keep in mind)\b(?: that)?|^from now on\b|^(?:always|never) \w+|^i (?:(?:strongly |really |usually |always )?prefer|"
    r"(?:really )?(?:like|dislike|hate)|live in|work (?:as|at|for|on)|am (?:a|an|working on|building|studying|allergic)|don't like|use\b)|"
    r"^my (?:name|favou?rite|preferred|project|job|company|goal)\b|^we (?:decided|agreed|chose|will use|are going with)\b|"
    r"^(?:i|we) (?:have )?decided\b|^(?:the|our|my) (?:project|app|repo|codebase|stack)\b.{0,60}\b(?:is|uses|runs)\b", re.I)


def _conversation(r: Result, title: str, turns: list[tuple[str, str, str]], day: str) -> None:
    if not turns:
        return
    r.conversations += 1
    asked = [t for role, t, _ in turns if role == "user"]
    answers = [t for role, t, _ in turns if role == "assistant"]
    parts = [f"Conversation \"{title}\"" + (f" on {day}" if day else "") + f", {len(turns)} message(s)."]
    if asked:
        parts.append("Asked: " + _short(asked[0], 300))
        if len(asked) > 1:
            parts.append("Asked last: " + _short(asked[-1], 300))
    if answers:
        parts.append("Last answer: " + _short(answers[-1], 500))
    r.items.append(Found("conversation", "\n".join(parts), "\n\n".join(f"{'You' if role == 'user' else 'Assistant'}: {t}" for role, t, _ in turns),
                         day, title))
    for role, text, when in turns:
        if role != "user" or len(text) > 6000:                      # a long message is pasted material, not the user talking
            continue
        for sentence in re.split(r"(?<=[.!?])\s+|\n+", re.sub(r"```.*?(?:```|$)", " ", text, flags=re.S)):
            s = sentence.strip()
            if 12 <= len(s) <= 300 and not s.endswith("?") and _LASTING.search(s):
                fact = re.sub(r"^(?:please )?(?:remember|note|keep in mind)\b[,:]?(?: that)?\s*|^from now on,?\s*", "", s, flags=re.I)
                if len(fact) >= 8:
                    fact = fact[0].upper() + fact[1:]
                    r.items.append(Found(classify(fact), fact, s, when or day, title, "found in one of your messages"))


def _short(text: str, n: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= n else text[:n].rsplit(" ", 1)[0] + " ..."


_HEADINGS = (("instruction", r"instruction|rule|behaviou?r|respond|tone|format"), ("preference", r"prefer|personal|about (?:me|you)|profile|interest|identity|likes"),
             ("decision", r"decision|decided"), ("project", r"project|goal|work|career|top of mind|recent"),
             ("knowledge", r"technical|knowledge|skill|tool|stack|environment|setup"))
_WORDS = (
    ("decision", r"\b(?:decided|agreed (?:to|on)|chose|settled on|going with|will use)\b"),
    ("instruction", r"^(?:always|never|don'?t|do not|please|use|avoid|answer|respond|reply|write|keep|call me|address me|when )\b|\b(?:should always|should never|wants? (?:answers|replies|responses))\b"),
    ("preference", r"\b(?:prefers?|likes?|dislikes?|hates?|favou?rite|enjoys?|loves?)\b|\b(?:name is|named|lives? in|based in|born|allergic|years? old)\b"),
    ("project", r"\b(?:projects?|building|developing|working on|launch(?:ing|ed)?|thesis|start-?up|repo(?:sitory)?|codebase)\b"),
    ("knowledge", r"\b(?:uses?|runs?|install(?:ed|s)?|version|gpu|cpu|ram|python|windows|linux|api|server|database|config(?:ured)?|library|framework|material|stress|torque)\b"),
)


def classify(text: str, heading: str = "") -> str:
    """The category a statement most likely belongs to. The user sees it and can change it before approving."""
    for table, where in ((_HEADINGS, heading), (_WORDS, text)):
        for category, pattern in table:
            if where and re.search(pattern, where, re.I):
                return category
    return "preference" if re.match(r"(?:i|my|user)\b", text, re.I) else "knowledge"


def day(value: Any) -> str:
    if value in (None, ""):
        return ""
    try:
        if isinstance(value, (int, float)):
            return datetime.fromtimestamp(value, timezone.utc).strftime("%Y-%m-%d")
        text = str(value).strip()
        m = re.search(r"\d{4}-\d{2}-\d{2}", text)
        if m:
            return m[0]
        for form in ("%B %d, %Y", "%b %d, %Y", "%d %B %Y", "%d %b %Y", "%Y"):
            try:
                return datetime.strptime(text, form).strftime("%Y-%m-%d" if form != "%Y" else "%Y")
            except ValueError:
                continue
    except (ValueError, OverflowError, OSError):
        pass
    return ""
