"""Which tools are described in full for the task at hand.

Every request carries the description of every tool: about 9,000 of the 24,576 tokens the local model can hold, most of it for
drawing parts in CAD, generating pictures and reading PDF files. Repairing a small program then had room for two files and one
test run; the history was summarised ten times in eleven minutes and the model kept reading the same files again.

A tool that the request has no use for is therefore shown in short form: its name, what it does and its arguments. It stays
available and works exactly the same, and a call that does not fit it is answered with the full description.
"""

from __future__ import annotations

import re

_PICTURE = r"imag|pictur|photo|draw|paint|poster|logo|icon|wallpaper|render|illustrat|sketch|artwork|\.(?:png|jpe?g|webp|bmp|gif)\b"
_PART = (r"\bcad\b|3[- ]?d\b|\bstl\b|\bstep\b|\bscad\b|model|\bpart\b|print|bracket|flange|shaft|gear|plate|housing|bolt|assembly|"
         r"\bmm\b|millimet|design|geometr")
_FIGURES = (r"\d\s*(?:mm|cm|m|kg|g|n|kn|nm|w|kw|mw|pa|kpa|mpa|gpa|rpm|bar|psi|hz|v|a|°c|k|j|kj|l|%)\b|calculat|formula|equation|stress|"
            r"torque|\bload|\bbeam|\bflow|heat|power|efficien|engineer|simulat|strength|voltage|thrust|velocity|pressure")
_PAPER = r"\bpdfs?\b|\.pdf\b|paper|document|datasheet|manual|scan|assignment|attach|thesis|report|\bpages?\b"
_ROUTE = r"trac(?:e|ing)|flow|path|sequence|diagram|repositor|call(?:s|ed|er)?\b|happens|how does|architect|codebase|where"

#: tool -> what a request says when it needs it. Wide on purpose: in doubt the tool is described in full.
NEEDED_FOR = {
    "make_3d_model": _PART, "inspect_3d_model": _PART,
    "generate_image": _PICTURE, "inspect_image": _PICTURE + r"|screenshot|diagram|chart|plot|graph",
    "engineering_solve": _FIGURES, "engineering_formulas": _FIGURES, "engineering_calculate": _FIGURES,
    "read_pdf": _PAPER,
    "repo_trace": _ROUTE,
    "web_cache_search": r"web|internet|online|research|source|article|page|site|http|earlier|found",
}


def short(request: str, used: set[str] = frozenset()) -> set[str]:
    """The tools to show in short form: not asked for by the words of the request, and not used earlier in the conversation."""
    return {name for name, words in NEEDED_FOR.items() if name not in used and not re.search(words, request or "", re.I)}
