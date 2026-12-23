"""Finding the text an edit means, when the model copied it with the wrong indentation.

`read_file` showed "  452          decelerations=..." : a line number, two spaces, then the line. The model took those two
spaces for part of the line. In one real task 26 of 30 edits failed for exactly that, and each failure led to another
read that showed the same thing. The numbers now end in "|"; this module handles what is still copied wrongly.

Only differences that cannot change the meaning are bridged: a line-number prefix, spaces at the end of a line, and the
same shift of indentation on every line. The match must be the only one in the file, and the new text gets the same shift.
"""
from __future__ import annotations

import ast
import difflib
import re

_NUMBERED = re.compile(r"^\s{0,6}\d+(?:\||  |\t)")


def _without_numbers(text: str) -> str:
    lines = text.split("\n")
    filled = [ln for ln in lines if ln.strip()]
    if filled and all(_NUMBERED.match(ln) for ln in filled):
        return "\n".join(_NUMBERED.sub("", ln, count=1) for ln in lines)
    return text


def _indent(line: str) -> str:
    return line[:len(line) - len(line.lstrip(" \t"))]


def _shift(line: str, by: int) -> str:
    if not line.strip() or by == 0:
        return line
    if by > 0:
        return " " * by + line
    return line[min(-by, len(_indent(line))):]


def locate(before: str, old: str, new: str) -> tuple[str, str, str] | None:
    """(the text really in the file, its replacement, what was different), or None if there is not exactly one place."""
    plain_old, plain_new = _without_numbers(old), _without_numbers(new)
    if plain_old != old and before.count(plain_old) == 1:
        return plain_old, plain_new, "line numbers removed"
    want = plain_old.strip("\n").split("\n")
    if not any(ln.strip() for ln in want):
        return None
    have = before.split("\n")
    keys = [ln.strip() for ln in want]
    found = []
    for i in range(len(have) - len(want) + 1):
        if all(have[i + k].strip() == key for k, key in enumerate(keys)):
            shifts = {len(_indent(have[i + k])) - len(_indent(want[k])) for k, key in enumerate(keys) if key}
            found.append((i, shifts))
    if len(found) != 1:
        return None
    i, shifts = found[0]
    if any("\t" in _indent(ln) for ln in have[i:i + len(want)] + plain_new.split("\n") + want) \
            and any(_indent(have[i + k]) != _indent(want[k]) for k, key in enumerate(keys) if key):
        return None                                  # tabs against spaces: how many is a guess
    first = next(k for k, key in enumerate(keys) if key)
    first_shift = len(_indent(have[i + first])) - len(_indent(want[first]))
    rest = {len(_indent(have[i + k])) - len(_indent(want[k])) for k, key in enumerate(keys) if key and k != first}
    if len(shifts) > 1 and len(rest) != 1:
        return None                                  # the lines moved differently: guessing here would break the code
    by = next(iter(rest)) if rest else first_shift
    real = "\n".join(have[i:i + len(want)])
    lines = plain_new.strip("\n").split("\n") if plain_new.strip("\n") else []
    moved = [_shift(ln, first_shift if n == 0 else by) for n, ln in enumerate(lines)]
    if not moved:                                    # a deletion takes the line break with it
        real = real + "\n" if i + len(want) < len(have) else real
    return real, "\n".join(moved), f"indentation adjusted by {by:+d} space(s)" if by else "spaces at line ends ignored"


def closest(before: str, old: str, context: int = 2) -> str:
    """The passage of the file most like `old`, exactly as it is, so that the next attempt can copy it."""
    want = [ln.strip() for ln in _without_numbers(old).split("\n") if ln.strip()]
    have = before.split("\n")
    if not want or len(have) > 20000:
        return ""
    stripped = [ln.strip() for ln in have]
    best, where = 0.0, -1
    size = len(want)
    for i in range(max(1, len(have) - size + 1)):
        head = difflib.SequenceMatcher(None, want[0], stripped[i])
        if head.real_quick_ratio() < 0.6 or head.quick_ratio() < 0.6:
            continue
        score = sum(difflib.SequenceMatcher(None, a, b).ratio() for a, b in zip(want, stripped[i:i + size])) / size
        if score > best:
            best, where = score, i
    if where < 0 or best < 0.55:
        return ""
    a, b = max(0, where - context), min(len(have), where + min(size, 25) + context)
    return "\n".join(f"{n + 1:>5}|{have[n]}" for n in range(a, b))


def syntax_note(path: str, before: str, after: str) -> str:
    """Says when an edit broke a Python file that was fine before ('' otherwise)."""
    if not path.lower().endswith((".py", ".pyw")):
        return ""
    try:
        ast.parse(after)
        return ""
    except (SyntaxError, ValueError) as exc:
        line, msg = getattr(exc, "lineno", None) or 1, getattr(exc, "msg", None) or str(exc)
    try:
        ast.parse(before)
    except (SyntaxError, ValueError):
        was = " (it did not parse before this edit either)"
    else:
        was = ""
    rows = after.split("\n")
    near = "\n".join(f"{n + 1:>5}|{rows[n]}" for n in range(max(0, line - 4), min(len(rows), line + 2)))
    return f"\nThe file is not valid Python now{was}: line {line}: {msg}. Fix this next:\n{near}"
