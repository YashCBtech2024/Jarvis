"""Which capability a visual request needs, decided before the model guesses.

Observed in a real session: "Can you generate a image for me please? Of
Jarvis" got "I don't have the ability to generate images" (true - there was
no image tool), then "Sure go with the 2nd option" got a 76-line Pillow
script that drew circles and the word JARVIS. Nothing told the model that
pictures, charts, diagrams and 3D parts are different jobs with different
tools, so it reached for the one it always has: code.

This is deliberately plain pattern matching, not a model call: it costs
nothing, is the same every time, and a wrong guess only adds a short note
the model may still reason past. It never blocks the user's own wording -
someone who asks for "a Python script that draws a spiral" gets code.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

IMAGE_GENERATION = "image_generation"
IMAGE_EDITING = "image_editing"
DIAGRAM = "diagram"
DATA_VISUALIZATION = "data_visualization"
CAD = "cad"
CODE = "code"
NONE = "none"

_IMAGE_NOUN = (r"(?:image|picture|pic|photo(?:graph)?|logo|icon|illustration|artwork|art\b|"
               r"wallpaper|poster|portrait|painting|drawing|sketch|concept art|banner|avatar|"
               r"render(?:ing)?|thumbnail|cover art|emblem|mascot|scene|landscape)")
_GEN_VERB = (r"(?:generate|create|make|draw|paint|design|render|produce|imagine|illustrate|"
             r"sketch|show me|give me|need|want|get me|can you do|do)")
_EDIT_VERB = (r"(?:edit|modify|change|retouch|recolou?r|restyle|repaint|enhance|touch up|"
              r"variation|make (?:it|this) look|turn (?:it|this) into|in the style of)")
_IMAGE_FILE = r"[\w./\\-]+\.(?:png|jpe?g|webp|bmp)\b"

_DIAGRAM = re.compile(
    r"\b(?:diagram|flow ?chart|sequence diagram|class diagram|uml|er diagram|entity.relationship|"
    r"mind ?map|org(?:anisation|anization)? chart|architecture (?:diagram|overview)|"
    r"block diagram|state machine|gantt|wiring diagram|circuit diagram|schematic|mermaid|graphviz)\b",
    re.I)
_DATA = re.compile(
    r"\b(?:chart|graph|plot|histogram|scatter|heat ?map|bar chart|pie chart|line chart|"
    r"visuali[sz]e (?:the |my |this )?(?:data|results|numbers|csv|metrics)|dashboard|trend)\b", re.I)
_CAD = re.compile(
    r"\b(?:3d (?:model|part|print(?:able)?)|stl\b|cad\b|printable|bracket|enclosure|mount|"
    r"spacer|gear(?:box)? part|mesh for printing)\b", re.I)
#: The user wants code as the deliverable, not a picture.
_CODE_ARTIFACT = re.compile(
    r"\b(?:script|program|function|class|code|module|app)\s+(?:that|which|to)\b|"
    r"\b(?:turtle|pygame|tkinter|svg code|generative art code|write (?:the )?code)\b", re.I)
_VIA_PYTHON = re.compile(r"\b(?:using|with|in|through|via)\s+(?:python|pil|pillow|code)\b", re.I)


@dataclass
class Route:
    kind: str
    reason: str = ""
    mentions_python: bool = False

    @property
    def visual(self) -> bool:
        return self.kind in (IMAGE_GENERATION, IMAGE_EDITING, DIAGRAM, DATA_VISUALIZATION, CAD)


#: A question about a document Jarvis should read, not a request to make something.
_ABOUT_A_DOCUMENT = re.compile(r"\.(?:pdf|docx?|pptx?)\b|\b(?:the|this|my|attached)\s+(?:pdf|document|"
                               r"paper|assignment|notes|scan|report)\b", re.I)


#: "Explain this diagram", "what does the chart show": a picture to read, not one to make.
_READS_A_PICTURE = re.compile(
    r"\b(?:explain|describe|read|analy[sz]e|inspect|identify|interpret|understand|look at|what(?:'s| is| are| does| do)|which|"
    r"how (?:does|many))\b[^.?!]{0,60}\b(?:this|the|that|these|attached|uploaded|my)\s+(?:\w+\s+){0,2}?(?:diagram|schematic|chart|"
    r"graph|plot|flow ?chart|drawing|picture|image|photo(?:graph)?|screenshot|circuit diagram)\b", re.I)


def classify(text: str) -> Route:
    t = " ".join((text or "").split())
    if not t:
        return Route(NONE)
    low = t.lower()
    via_python = bool(_VIA_PYTHON.search(t))
    has_image_word = re.search(rf"\b{_IMAGE_NOUN}", low) is not None

    if _ABOUT_A_DOCUMENT.search(t) and not re.search(rf"\b{_GEN_VERB}\b", low):
        # "In the PDF, which blocks does the diagram show?" reads a diagram;
        # it does not ask for one to be drawn.
        return Route(NONE, "a question about a document")
    if _READS_A_PICTURE.search(t) and not re.search(r"\b(?:generate|create|make|draw|design|render|edit|turn)\b", low):
        return Route(NONE, "a question about a picture")
    if _CODE_ARTIFACT.search(t) and not re.search(r"\b(?:an?|the)\s+" + _IMAGE_NOUN + r"\s+of\b", low):
        return Route(CODE, "asks for code as the deliverable")
    if _CAD.search(t):
        return Route(CAD, "a 3D part")
    if re.search(_IMAGE_FILE, t, re.I) and re.search(rf"\b{_EDIT_VERB}", low):
        return Route(IMAGE_EDITING, "changes an existing image file", via_python)
    if _DIAGRAM.search(t):
        return Route(DIAGRAM, "a diagram whose structure matters")
    if _DATA.search(t) and not has_image_word:
        return Route(DATA_VISUALIZATION, "a chart of data")
    if has_image_word and (re.search(rf"\b{_GEN_VERB}\b", low)
                           or re.search(rf"\b(?:an?|the)\s+(?:\w+\s+){{0,3}}{_IMAGE_NOUN}\s+of\b", low)):
        return Route(IMAGE_GENERATION, "asks for a picture", via_python)
    return Route(NONE)


#: Words that start new coding work rather than answer the last question.
_NEW_WORK = re.compile(
    r"\b(?:write|implement|fix|refactor|debug|rename|parser|function|class|tests?|bug|"
    r"module|endpoint|database|install|deploy|commit|explain|why|how does|"
    # asking for the drawing code itself is a decision the user is entitled to make
    r"script|code|pillow|pil|turtle|pygame)\b", re.I)


def follow_up(text: str, previous: Route | None) -> Route:
    """A short reply ("sure, do the 2nd option") continues the last visual request.

    Short and free of new coding work: "make it darker", "go with the 2nd
    option", "save it in assets". Not "now write a parser for the config".
    """
    route = classify(text)
    if route.kind != NONE or previous is None or not previous.visual:
        return route
    if len(text.split()) <= 14 and not _NEW_WORK.search(text):
        return Route(previous.kind, "continues the previous request",
                     previous.mentions_python or bool(_VIA_PYTHON.search(text)))
    return route


def note_for(route: Route, image_status: dict | None = None, text: str = "", hands_off: bool = False) -> str:
    """The routing note added under the user's message, or ""."""
    if route.kind == IMAGE_GENERATION:
        status = image_status or {}
        if not status.get("available", False):
            return (
                "[Routing: this asks for a generated picture, but local image generation is not "
                f"available ({status.get('reason') or 'not installed'}). Say so plainly and offer "
                "alternatives: a diagram, a chart, a written description, or installing it "
                "(IMAGEGEN.md). Do not write a drawing script in its place unless the user then "
                "asks for one.]")
        extra = (" The user mentioned Python: a drawing script only produces primitive shapes, so "
                 "make the picture with generate_image and say so; write code only if they want "
                 "the code itself." if route.mentions_python else "")
        return ("[Routing: this is an image-generation request. Call generate_image with a "
                "descriptive prompt (subject, composition, style, colours, lighting), and a path "
                "if the user named one. Do not write a Pillow/turtle/matplotlib drawing script."
                + extra + "]")
    if route.kind == IMAGE_EDITING:
        return ("[Routing: this changes an existing image. For a restyle or variation, call "
                "generate_image with input_image set to that file and strength 0.3-0.7 (it "
                "repaints the whole picture guided by the original). Exact edits - crop, resize, "
                "rotate, convert, add text - are better done with a short Pillow script.]")
    if hands_off and route.kind in (DIAGRAM, DATA_VISUALIZATION):
        return ("[Routing: this is a diagram whose boxes, arrows and labels must be exact. Write it as a ```mermaid block in your "
                "answer. The user said that no file may be changed, so save nothing.]")
    if route.kind == DIAGRAM:
        return ("[Routing: this is a diagram whose boxes, arrows and labels must be exact. Write "
                "it as Mermaid (or Graphviz, or matplotlib) and save the file; generate_image "
                "cannot draw exact structure or readable labels.]")
    if route.kind == DATA_VISUALIZATION:
        return ("[Routing: this is a chart of data. Write plotting code (matplotlib), run it, "
                "and save the figure; generate_image cannot plot real numbers.]")
    if route.kind == CAD:
        # The design comes first: an aircraft request once became two cones and a
        # slab because nothing asked what an aircraft is made of.
        from ..cad_design import brief_for
        return ("[Routing: this is a 3D part. " + brief_for(text) + " Then call make_3d_model; "
                "its result has a geometry check AND a design check - the part is finished only "
                "when both pass.]")
    return ""


_DRAWING_IMPORTS = re.compile(
    r"^\s*(?:from\s+PIL\s+import[^\n]*\bImageDraw\b|import\s+turtle\b|from\s+turtle\s+import|"
    r"import\s+pygame\b|from\s+PIL\s+import\s+\*)", re.M)


def substitutes_drawing(route: Route | None, tool_name: str, args: dict) -> bool:
    """A drawing script written in place of a requested picture."""
    if route is None or route.kind != IMAGE_GENERATION:
        return False
    if tool_name != "write_file":
        return False
    path = str(args.get("path") or "").lower()
    if not path.endswith(".py"):
        return False
    return bool(_DRAWING_IMPORTS.search(str(args.get("content") or "")))
