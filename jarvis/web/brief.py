"""What a research request really asks: the thing, and the separate questions about it.

"Research the CFM LEAP-1A engine. Find its bypass ratio, overall pressure ratio, maximum thrust, fan diameter ... Use
authoritative sources and cite every figure" went out as one query of eighteen keywords. No index has a page with all of them, so
nothing was found; and every page that was found was judged by how many of those words it held, so the article about the engine
itself counted as beside the point. Here the same request becomes

    subject   CFM LEAP-1A engine
    aspects   bypass ratio | overall pressure ratio | maximum thrust | fan diameter | ...
    rules     (how to work: sources, citations, form) - never searched for

and each aspect is searched, looked for in the sources, and reported as found or not found on its own. A request with one question
has no aspects and takes the same path as before.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

MAX_ASPECTS = 8

_LEAD = re.compile(
    r"^\W*(?:(?:jarvis|hey|ok|okay|please|kindly|can you|could you|would you|i want you to|i need you to|i want to know|i would like to know)[,\s]+)*"
    r"(?:(?:do|perform|conduct|run|make|carry out|give me|write|prepare|start)\s+(?:me\s+)?(?:an?\s+|some\s+)?(?:\w+[\s-]){0,2}?"
    r"(?:research|study|investigation|review|report|comparison|analysis|search)(?:\s+(?:report|study))?\s*(?:on|about|into|of|for|:)?\s+|"
    r"(?:research|investigate|study|explore|examine|analy[sz]e|evaluate|assess|look (?:up|into)|find out(?: about)?|find|search(?: for)?|"
    r"tell me(?: about)?|explain|describe|determine|check)\b(?:\s+(?:on|about|into|for|the (?:internet|web)(?: for)?|online(?: for)?))*\s*)+",
    re.I)
# How to work, not what to find out. Matched at the start of a clause.
_RULE = re.compile(
    r"^\W*(?:(?:and|then|also|please|finally|next|always|do|but)\W+)*(?:"
    r"(?:use|using|prefer|prioriti[sz]e|rely on|consult|cite|citing|quote|include|give|list|provide|add|read|check|open)\b.{0,90}\b"
    r"(?:sources?|citations?|references?|links?|urls?|quotes?|documents?|databases?|publications?|figure|claim)\b|"
    r"cite\b|(?:clearly\s+)?(?:separate|distinguish|differentiate|mark|label|flag|state|say|note|tell me|indicate|report)\b.{0,80}\b"
    r"(?:verified|estimat\w*|uncertain\w*|confiden\w*|unverified|assum\w*|contradict\w*|disagree\w*|conflict\w*|missing|not found)\b|"
    r"(?:do not|don'?t|never|avoid|without)\b|"
    r"(?:compare|check)\b.{0,30}\b(?:verified|estimated|uncertain)\b|"
    r"compare (?:their|the|these|those)? ?(?:results?|findings|studies|sources?|conclusions?|evidence|numbers|figures)\b|"
    r"(?:create|write|save|make|put|store|produce|prepare|generate|summari[sz]e|present|format|keep|answer|reply|respond|return)\b|"
    r"(?:verify|double[- ]check|cross[- ]check|validate)\b)", re.I)
_ASK = re.compile(
    r"^\W*(?:(?:and|then|also|please|next|finally)\W+)*(?:"
    r"(?:find(?: out)?|determine|identify|list|give(?: me)?|get|report|include|cover|explain|describe|discuss|analy[sz]e|compare|look at|"
    r"focus on|collect|state|summari[sz]e|calculate|tell me|show|evaluate|examine|research|investigate)\b"
    r"(?:\s+(?:me|about|on|out|for))?|what (?:is|are|was|were)|which|how)\s*", re.I)
_ITS = re.compile(r"^(?:its|their|the|a|an|this|these|his|her|any|all|some|each|engine'?s|following|information on|details (?:of|on)|data on|values? (?:of|for))\s+", re.I)
_LIST_ITEM = re.compile(r"^\s*(?:[-*•–]|\(?\d{1,2}[.)]|\(?[a-h][.)])\s+")
_STANCE = re.compile(r"\b(?:support\w*|confirm\w*|agree\w*)\b.{0,30}\b(?:and|or|as well as|and/or)\b.{0,30}\b"
                     r"(?:challeng\w*|contradict\w*|refut\w*|oppos\w*|against|disput\w*|question\w*|disagree\w*)\b|\bfor and against\b|"
                     r"\bpros and cons\b|\bboth sides\b", re.I)
_QUALIFIER = re.compile(r"\s+(?:at|for|in|on|during|under|when|while|with|within|as|from|to|versus|vs\.?|compared (?:to|with)|against|over)\s+", re.I)
_VERB = re.compile(r"\s+(?:is|are|was|were|can|could|does|do|will|would|really|actually|effective\w*|efficient|worth\w*|useful|works?|"
                   r"recovers?|saves?|improves?|reduces?|increases?|affects?)\b", re.I)
_SMALL = frozenset("the a an its their of and or in on at for to with that this these those is are was were be which what how".split())


@dataclass
class Brief:
    subject: str                                        # the thing: what a page has to be about
    context: str = ""                                   # its qualifier: "highway speeds", "grid storage"
    aspects: list[str] = field(default_factory=list)    # separate questions, in the order asked
    stance: bool = False                                # evidence for and against is wanted

    @property
    def multi(self) -> bool:
        return len(self.aspects) >= 2


def _words(s: str) -> list[str]:
    return [w for w in re.findall(r"[A-Za-z0-9][\w.+/%-]*", s) if w.lower() not in _SMALL]


def _tidy(s: str) -> str:
    s = re.sub(r"\s+", " ", s).strip(" \t,;:.!?-–•*()")
    for _ in range(3):
        s = _ITS.sub("", s)
    return re.sub(r"\s+(?:and|or|with|of|for)$", "", s).strip()


def split_list(text: str) -> list[str]:
    """'bypass ratio, thrust and fan diameter' -> three items; 'energy density and cycle life' -> two; 'trial and error' stays."""
    text = re.sub(r"\((?:[^()]*)\)", " ", text)
    parts = [p for p in re.split(r"\s*[,;]\s*(?:and\s+|or\s+|as well as\s+)?", text) if p.strip()]
    out = []
    for i, p in enumerate(parts):
        # An "and" separates items in the last place of a list, or between two items that each stand alone.
        if i == len(parts) - 1:
            two = re.split(r"\s+(?:and|as well as|plus)\s+", p)
            if len(two) == 2 and (len(parts) > 1 or all(len(_words(x)) >= 2 for x in two)):
                out += two
                continue
        out.append(p)
    return out


def _subject(clause: str) -> tuple[str, str]:
    """'whether regenerative braking is effective at highway speeds' -> ('regenerative braking', 'highway speeds')."""
    s = re.sub(r"^\W*(?:whether|if|how (?:effective|efficient|good|well|much|far)?|why|what|that|the claim that|the (?:use|effectiveness|efficiency|"
               r"performance|role|impact|effect) of)\b\s*(?:is|are|does|do|can)?\s*", "", clause.strip(), flags=re.I)
    s = _tidy(s)
    head, context = s, ""
    m = _VERB.search(s)
    if m and m.start() > 3:
        head, rest = s[: m.start()], s[m.end():]
        q = _QUALIFIER.search(" " + rest)
        context = (" " + rest)[q.end():] if q else ""
    else:
        q = _QUALIFIER.search(s)
        if q and q.start() > 3:
            head, context = s[: q.start()], s[q.end():]
    return _tidy(head), " ".join(_words(context)[:5])


_NOT_A_THING = re.compile(r"^(?:effect|impact|role|influence|relationship|difference|comparison|use|history|state|future|advantages?|disadvantages?)\b", re.I)


def parse(request: str) -> Brief:
    text = re.sub(r"[ \t]+", " ", (request or "").strip())
    text = re.sub(r"(?<=[a-z])\s*\n+(?=[a-z])", " ", text)              # a wrapped line, not a new item
    clauses: list[tuple[str, bool]] = []                                 # (text, is a list item)
    for line in text.split("\n"):
        if not line.strip():
            continue
        item = bool(_LIST_ITEM.match(line))
        line = _LIST_ITEM.sub("", line)
        for sentence in re.split(r"(?<=[.!?;])\s+(?=[A-Z0-9\"'])", line):
            if sentence.strip(" .;:!?"):
                clauses.append((sentence.strip(), item))
                item = False if not item else item
    if not clauses:
        return Brief("")
    stance = bool(_STANCE.search(text))
    first, _ = clauses[0]
    body = _LEAD.sub("", first).strip()
    aspects: list[str] = []
    # "Research the LEAP-1A engine: bypass ratio, thrust and fan diameter" / "... including its ..."
    m = re.search(r"\s*(?::|,?\s+(?:including|covering|focusing on|with (?:a )?focus on|especially|specifically|in terms of|with respect to|and (?:find|"
                  r"determine|explain|identify|compare|include|report)\b(?: out)?))\s+(?=\S)", body, re.I)
    tail = ""
    if m and m.start() > 3:
        body, tail = body[: m.start()], body[m.end():]
    # "the bypass ratio, thrust and fan diameter of the LEAP-1A"
    m = re.match(r"(?:what (?:is|are)\s+)?(?:the\s+)?(.+?(?:,| and ).+?)\s+(?:of|for)\s+(?:the\s+|an?\s+)?([^,]+)$", body.rstrip(" .?!"), re.I)
    if m and not _NOT_A_THING.match(m.group(1)) and not re.match(r"(?:whether|if|how)\b", body, re.I):
        items = [_tidy(x) for x in split_list(m.group(1))]
        if len(items) >= 2 and all(1 <= len(_words(x)) <= 5 for x in items):
            aspects += items
            body = m.group(2)
    subject, context = _subject(body)
    for clause, item in ([(tail, False)] if tail else []) + clauses[1:]:
        # "explain which factors affect it, compare their results, and do not combine ..." : each part is judged by itself.
        pieces = [clause] if item else re.split(r"[,;]?\s+(?:and\s+(?:then\s+)?|then\s+)?(?=(?:do not|don'?t|never|compare (?:their|the results)|cite|use|"
                                                r"explain|separate|distinguish|save|create|write|tell me|summari[sz]e|state|verify)\b)", clause)
        for piece in pieces:
            piece = piece.strip(" ,;.")
            if not piece or _RULE.match(piece) or (_STANCE.search(piece) and len(_words(piece)) < 12):
                continue
            asked = _ASK.sub("", piece) if not item else _LEAD.sub("", piece)
            asked = re.sub(r"\s+(?:using|based on|with)\s+(?:only\s+)?(?:[\w-]+\s+){0,3}(?:sources?|citations?|references?)\b.*$", "", asked, flags=re.I)
            for part in ([asked] if item else split_list(asked)):
                part = _tidy(part)
                if 1 <= len(_words(part)) <= 12 and not _RULE.match(part):
                    aspects.append(" ".join(part.split()[:14]))
    seen, uniq = {" ".join(_words(subject)).lower()}, []
    for a in aspects:
        k = " ".join(_words(a)).lower()
        if k and k not in seen:
            seen.add(k)
            uniq.append(a)
    if stance or (uniq and context):
        about = context or subject
        extra = [f"{about}: evidence that it works", f"{about}: limits and evidence against", f"{about}: figures given"] if stance else [context]
        uniq = extra + uniq
    return Brief(subject, context, uniq[:MAX_ASPECTS], stance)


# -- the same thing in other words --------------------------------------------------------------------------------------

#: A source says "OPR 40:1", "143 kN take-off rating" or "SiC/SiC shrouds" where the request says overall pressure ratio, maximum
#: thrust or hot-section materials. General engineering vocabulary; the first entries are used for a second search.
_SAME = [
    (r"\boverall pressure ratio|compression ratio\b", "OPR", "compressor pressure ratio", "pressure ratio"),
    (r"\bthrust\b", "take-off thrust", "thrust rating", "kN", "lbf"),
    (r"\bbypass ratio\b", "BPR"),
    (r"\bhot[- ]section|high[- ]temperature material", "ceramic matrix composite", "turbine shroud", "superalloy", "CMC", "combustor", "coating"),
    (r"\bfuel[- ](?:efficien\w*|econom\w*|burn|consum\w*)", "fuel burn", "specific fuel consumption", "fuel consumption", "SFC", "fuel efficiency",
     "less fuel", "fuel saving"),
    (r"\benergy (?:recover\w*|recuperat\w*)|regenerat\w* energy", "energy recovery", "recovered energy", "recuperation", "regeneration efficiency"),
    (r"\bhighways?|motorways?|freeways?\b", "highway driving cycle", "motorway", "HWFET", "freeway", "highway", "highway cycle", "high vehicle speed", "higher speed"),
    (r"\bcosts?|price|pricing\b", "cost per kWh", "price", "cost", "economic"),
    (r"\bcycle life|lifetime|durability|lifespan\b", "capacity retention", "cycles", "degradation", "service life"),
    (r"\benergy density|specific energy\b", "specific energy", "Wh/kg", "Wh/L"),
    (r"\bemissions?\b", "CO2", "NOx", "greenhouse gas"),
    (r"\bweight|mass\b", "mass", "weight", "kg"),
    (r"\befficienc(?:y|ies)\b", "efficiency", "losses"),
    (r"\bnoise\b", "dB", "acoustic"),
    (r"\bevidence that it works\b", "recovered", "increase range", "energy saving", "improve", "reduce consumption"),
    (r"\blimits and evidence against\b", "limited", "negligible", "losses", "low efficiency", "drag", "coasting", "less effective"),
]


def queries(brief: Brief, limit: int) -> list[str]:
    """The thing itself, the thing in its setting, then one query for each question. Short: an index wants every word on the page."""
    out = [brief.subject]
    if brief.context:
        out.append(f"{brief.subject} {brief.context}")
    for a in brief.aspects:
        if a == brief.context or a.endswith(": figures given"):
            continue
        if a.endswith((": evidence that it works", ": limits and evidence against")):
            # Titles say "highway driving cycle", not "evidence that it works at highway speeds".
            other = synonyms(brief.context) or [f"{brief.context} effectiveness", f"{brief.context} limitations"]
            a = other[0] if a.endswith("works") else other[min(1, len(other) - 1)]
        words = [w for w in _words(re.split(r"\s+(?:compared|relative|versus|vs)\b", a)[0]) if w.lower() not in ("factors", "affect", "values")]
        out.append(" ".join([brief.subject, *[w for w in words if w.lower() not in brief.subject.lower()]][:8]))
    return list(dict.fromkeys(q.strip() for q in out))[:limit]


def synonyms(aspect: str, every: bool = False) -> list[str]:
    """Other words for what an aspect asks. every: also the ones that are already part of its own wording."""
    return list(dict.fromkeys(w for pattern, *words in _SAME if re.search(pattern, aspect, re.I) for w in words
                              if every or w.lower() not in aspect.lower()))


_CLAIMED = re.compile(r"\b(?:estimat\w*|approximate\w*|about|around|roughly|up to|expect\w*|project(?:ed|ions?)|predict\w*|target\w*|goal|aims?|aimed|"
                      r"claim\w*|promis\w*|would|could|might|is said to|advertis\w*|simulat\w*|theoretical\w*|calculated)\b[^.;]{0,45}?\d|"
                      r"\d[^.;]{0,30}?\b(?:estimated|approximately|expected|projected|predicted|targeted|claimed|theoretical\w*|simulated)\b", re.I)


def standing(sentence: str) -> str:
    """How the source itself puts it: 'estimate or claim' when its own words hedge, '' when it is stated as a fact."""
    return "the source gives this as an estimate, target or claim" if _CLAIMED.search(sentence or "") else ""
