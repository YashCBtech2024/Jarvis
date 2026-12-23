"""When the user said that nothing may be changed, nothing is changed.

"Do not change any file" used to be a sentence the model could forget, and Jarvis's own hint to save a diagram made it
forget: a read-only analysis left a file in the project. Now the tools that write refuse for the rest of the task. Only
a ban on every change counts; "don't change any other files" or "leave the tests alone" is a matter for the model.
"""
from __future__ import annotations

import re

_ANY = r"(?:(?:any|the|my|your|existing|source|project|of|these|those|single|one)\s+){0,4}(?:files?|code|codebase|project|repo(?:sitory)?|anything|thing)\b"
_CHANGE = r"(?:chang|modify|modifi|edit|alter|touch|writ|creat|updat|delet|mak)(?:e|es|ing|y|ying|t|ting|ten)?"
_BAN = re.compile(
    rf"\b(?:do not|don'?t|never|must not|mustn'?t|without|not)\s+(?:{_CHANGE}(?:\s*(?:,|/|or|and|,\s*or)\s*)?){{1,3}}\s*{_ANY}"
    r"|\b(?:no|make no|zero)\s+(?:file |code )?(?:changes|modifications|edits)\b(?!\s+(?:were|was|are|is|have|has|detected|found|since))"
    r"|\bread[- ]only\s+(?:analysis|task|review|investigation|inspection|mode|request|question|look)\b|\b(?:this|it) is read[- ]only\b", re.I)
_LIMITED = re.compile(r"^\W{0,3}(?:other than|except|besides|unless|until|yet|but\b.{0,30}\b(?:write|save|create)|outside|in (?:the )?[\w./\\-]+ (?:folder|directory)|"
                      r"that|which|whose|named|called|you (?:don'?t|do not)|before|apart from|if\b|without (?:asking|permission|my))", re.I)
_WANTED = re.compile(r"\b(?:fix|repair|implement|refactor|rename|correct|add|remove|delete|update|change|edit|modify)\b.{0,60}\b(?:it|them|this|code|files?|functions?|bug|tests?|\w+\.\w{1,4})\b|"
                     r"\b(?:save|write|create|generate|export|put)\b[^.\n]{0,60}(?:\bfiles?\b|\bfolder\b|\bto disk\b|\b[\w-]+\.(?:md|txt|py|js|json|csv|html|docx|pdf|png|svg|mmd)\b)", re.I)
ADDED = "Added by the user while the work was going on:"

#: Tools that leave something behind in the project.
WRITING = {"write_file", "edit_file", "multi_edit", "delete_path", "move_path", "git_commit", "git_branch", "generate_image", "make_3d_model"}
#: Commands that write without doubt. Programs and tests may run: whether they may is asked as always.
_WRITING_COMMAND = re.compile(r"(?:^|[;&|]\s*)(?:set-content|add-content|out-file|new-item|remove-item|move-item|copy-item|rename-item|del|erase|rd|rmdir|rm|mv|cp|"
                              r"copy|move|ren|mkdir|md|touch|tee|git\s+(?:add|commit|checkout|reset|restore|stash|apply|merge|rebase|clean|rm|mv))\b|"
                              r"(?<![\d=<>-])>{1,2}\s*(?!&|\$null|/dev/null|nul\b)[\w./\\\"'$]", re.I)
REFUSAL = ("the user said that no file may be changed in this task, so nothing is written, moved or deleted. Put the result - also a diagram or a "
           "report - into your answer, as text. Do not try another way of writing it")


def _bans(text: str) -> bool:
    for m in _BAN.finditer(text):
        if not re.search(r"\bother\b", m.group(0), re.I) and not _LIMITED.match(text[m.end():]):
            rest = text[:m.start()] + "\n" + text[m.end():]
            return not _WANTED.search(rest)
    return False


def forbidden(request: str) -> bool:
    """Did the user rule out every change? What was added last counts: "now fix it" ends the ban."""
    ban = False
    for i, part in enumerate(str(request or "").split(ADDED)):
        if _bans(part):
            ban = True
        elif i and _WANTED.search(part):
            ban = False
    return ban


def refuses(request: str, tool: str, args: dict) -> bool:
    if tool not in WRITING and tool != "run_command":
        return False
    if tool == "git_branch" and not (args.get("create") or args.get("switch")):
        return False
    if tool == "run_command" and not _WRITING_COMMAND.search(str(args.get("command") or "")):
        return False
    return forbidden(request)
