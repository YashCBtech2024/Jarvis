"""Pictures given to Jarvis: opened, shown to the vision model before it answers, and looked up only when asked."""
from __future__ import annotations

import io
from pathlib import Path

import pytest
from PIL import Image

from jarvis import vision
from jarvis.agent import own_words
from jarvis.brain import visual
from jarvis.tools.base import ToolContext
from jarvis.tools.vision_tools import InspectImage
from test_agent_loop import ScriptedProvider, make_agent, text_turn, tool_turn

SEEN = ("OBJECT: a wristwatch\nTEXT AND MARKINGS: 'F[unclear]SIL' on the dial\nIDENTIFICATION: Fossil, from the logo\n"
        "CONFIDENCE: high for the object\n**SEARCH TERMS:** Fossil automatic skeleton watch blue dial")


class Seeing(ScriptedProvider):
    supports_vision = True

    def __init__(self, turns=(), answer=SEEN):
        super().__init__(turns)
        self.answer, self.looks = answer, []

    def look(self, images, prompt, **kw):
        self.looks.append((images, prompt))
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer, {"finish": "stop"}


def picture(path: Path, size=(400, 300), mode="RGB", colour="red", **kw) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new(mode, size, colour).save(path, **kw)
    return path


def ctx(config, provider):
    agent = make_agent(config, provider)
    return agent.tool_ctx


# -- preparing the picture ------------------------------------------------------------------

@pytest.mark.parametrize("name", ["a.png", "a.jpg", "a.webp", "a.bmp", "a.gif", "a.tiff"])
def test_common_formats_become_a_png_of_bounded_size(tmp_path, name):
    png, info = vision.load(picture(tmp_path / name, (3200, 1000)))
    im = Image.open(io.BytesIO(png))
    assert im.format == "PNG" and im.mode == "RGB" and im.size == (1600, 500) and info["size"] == (3200, 1000)


def test_phone_rotation_and_transparency(tmp_path):
    exif = Image.Exif()
    exif[0x0112] = 6
    _, info = vision.load(picture(tmp_path / "phone.jpg", (400, 200), exif=exif))
    assert info["shown"] == (200, 400)
    png, _ = vision.load(picture(tmp_path / "clear.png", (10, 10), "RGBA", (0, 0, 0, 0)))
    assert Image.open(io.BytesIO(png)).getpixel((5, 5)) == (255, 255, 255)


def test_a_region_is_enlarged(tmp_path):
    im = Image.new("RGB", (400, 400), "white")
    im.paste("blue", (200, 200, 400, 400))
    im.save(tmp_path / "q.png")
    png, info = vision.load(tmp_path / "q.png", "bottom-right")
    assert info["shown"] == (400, 400) and Image.open(io.BytesIO(png)).getpixel((10, 10)) == (0, 0, 255)


def test_unusable_files_say_why(tmp_path, monkeypatch):
    (tmp_path / "broken.png").write_bytes(b"\x89PNG\r\n\x1a\nnot a picture")
    with pytest.raises(vision.PictureError, match="could not be opened"):
        vision.load(tmp_path / "broken.png")
    (tmp_path / "x.heic").write_bytes(b"0")
    with pytest.raises(vision.PictureError, match="PNG or JPEG"):
        vision.load(tmp_path / "x.heic")
    monkeypatch.setattr(vision, "MAX_PIXELS", 100)
    with pytest.raises(vision.PictureError, match="too large"):
        vision.load(picture(tmp_path / "big.png", (20, 20)))


def test_search_terms():
    assert vision.search_terms(SEEN) == "Fossil automatic skeleton watch blue dial"
    assert vision.search_terms("OBJECT: a ball bearing") == "ball bearing"
    assert vision.search_terms("nothing here") == ""


def test_a_model_that_counts_on_and_on_is_cut_and_marked():
    loop = "\n".join(['- "FOSSIL" on the dial', *['- "1", "2", "3", "4", "5", "6" on the dial'] * 20])
    out = vision.settle(loop)
    assert out.count("steps of 1 near 1") == 1 and "NOT reliable" in out and "FOSSIL" in out
    assert vision.settle(SEEN) == SEEN


@pytest.mark.parametrize("line, kept", [
    ('- "20", "25", "30", "35", "40", "45", "50", "55", "100" on the scale', True),       # not one step: as written
    ('- "20", "25", "30", "35", "40", "45", "50" on the scale', False),
    ('dimensions 30, 45, 25, 40, 80, 50 mm', True), ('"05", "10", "15"', True)])
def test_counting_is_not_reading(line, kept):
    out = vision.settle(line)
    assert (out == line) is kept
    assert kept or "steps of 5" in out and "NOT certain" in out and "50" not in out


def test_the_brand_read_in_the_picture_must_be_on_the_page():
    seen = "OBJECT: wristwatch held in hand\nIDENTIFICATION:\n- Brand: Fossil.\n- Model: Inferred."
    assert vision.brand_of(seen) == "Fossil" and vision.search_terms(seen) == "Fossil wristwatch"
    assert vision.brand_of("never state a brand, model or number it did not see") == ""        # Jarvis's own note
    assert vision.brand_of("- Brand: not visible") == "" == vision.brand_of("Brand: unclear")
    assert not vision.is_about(["watch"], "Patek Philippe", "A watch maker. watch watch watch watch", "Fossil")


def test_the_same_picture_is_looked_at_once_per_request(config, project):
    picture(project / "a.png")
    provider = Seeing()
    c = ctx(config, provider)
    c.pictures_seen = set()
    InspectImage().run(c, {"path": "a.png"})
    again = InspectImage().run(c, {"path": "a.png", "question": "what words?"})
    assert again.ok and "Already looked" in again.content and len(provider.looks) == 1
    assert "full size" in InspectImage().run(c, {"path": "a.png", "region": "top"}).content and len(provider.looks) == 1
    picture(project / "big.png", (3000, 2000))                # shown smaller than it is: a close-up shows more
    InspectImage().run(c, {"path": "big.png"})
    InspectImage().run(c, {"path": "big.png", "region": "top"})
    assert len(provider.looks) == 3


def test_the_model_does_not_look_again_at_what_jarvis_showed_it(config, project):
    """The guard was reset after Jarvis's own look, so the second look still took its 47 s."""
    p = picture(project / "watch.png")
    provider = Seeing([tool_turn("inspect_image", {"path": "watch.png"}), text_turn("A watch."), text_turn("A watch.")])
    agent = make_agent(config, provider)
    agent.attached_images = [str(p)]
    agent.run_turn(attach("Inspect this watch.", p))
    assert len(provider.looks) == 1


def test_only_the_local_server_gets_its_own_sampling_fields(project):
    """It was tied to the provider's name first, which is the generic one, so it never applied."""
    from jarvis.providers.llamacpp import LlamaCppProvider
    from jarvis.providers.openai_compat import OpenAICompatProvider
    assert LlamaCppProvider.dry_sampling and not getattr(OpenAICompatProvider, "dry_sampling", False)
    sent = []

    class Local(Seeing):
        dry_sampling = True

        def look(self, images, prompt, **kw):
            sent.append(kw)
            return super().look(images, prompt)
    vision.look(Local(), picture(project / "a.png"))
    assert sent[0]["sampling"]["dry_multiplier"] > 0


def test_a_page_must_be_about_the_kind_of_thing_in_the_picture():
    words = vision.object_words("OBJECT: wristwatch held in a hand.\nSEARCH TERMS: Fossil automatic skeleton watch")
    assert words == ["wristwatch", "watch"]
    assert not vision.is_about(words, "Fossil Skeleton of Uintatherium", "An almost complete skeleton. Watch the video.")
    assert vision.is_about(words, "Fossil Group", "It makes watches. A watch brand. Smartwatches too. Its watches sell.")
    assert vision.is_about(words, "Skeleton watch", "")


# -- the tool ---------------------------------------------------------------------------------

def test_the_picture_itself_reaches_the_model(config, project):
    picture(project / "part.png")
    provider = Seeing()
    out = InspectImage().run(ctx(config, provider), {"path": "part.png", "question": "what is it?"})
    images, prompt = provider.looks[0]
    assert out.ok and Image.open(io.BytesIO(images[0])).getpixel((5, 5)) == (255, 0, 0)
    assert "what is it?" in prompt and "wristwatch" in out.content and "400x300" in out.content


def test_no_vision_or_a_failure_is_an_error_not_a_description(config, project):
    from jarvis.providers.base import ProviderError
    picture(project / "part.png")
    blind = InspectImage().run(ctx(config, ScriptedProvider([])), {"path": "part.png"})
    broken = InspectImage().run(ctx(config, Seeing(answer=ProviderError("out of memory"))), {"path": "part.png"})
    silent = InspectImage().run(ctx(config, Seeing(answer="")), {"path": "part.png"})
    for out in (blind, broken, silent):
        assert not out.ok and "NOT looked at" in out.content
    assert "out of memory" in broken.content


def test_read_file_points_to_the_tool(config, project):
    from jarvis.tools import default_registry
    picture(project / "part.png")
    out = default_registry().get("read_file").run(ctx(config, Seeing()), {"path": "part.png"})
    assert "inspect_image" in out.content


# -- in a conversation ---------------------------------------------------------------------------

def attach(text, path):
    return f"{text}\n\n[attached picture {path.name}, saved at {path}. Jarvis looks at it with inspect_image (path {path}).]"


def test_an_attached_picture_is_looked_at_before_the_first_answer(config, project):
    p = picture(project / "watch.png")
    provider = Seeing([text_turn("It is a watch.")])
    agent = make_agent(config, provider)
    agent.attached_images = [str(p)]
    assert agent.run_turn(attach("Inspect this watch.", p)) == "It is a watch."
    asked = provider.calls[0]["messages"]
    assert [m["role"] for m in asked[-3:]] == ["user", "assistant", "tool"] and "wristwatch" in asked[-1]["content"]
    assert len(provider.looks) == 1 and "Inspect this watch." in provider.looks[0][1]
    assert str(p) not in provider.looks[0][1]
    agent.run_turn("thanks")
    assert len(provider.looks) == 1                      # only with the message it came with


def test_a_failed_look_reaches_the_model_as_a_failure(config, project):
    p = picture(project / "watch.png")
    provider = ScriptedProvider([text_turn("I could not look.")])
    agent = make_agent(config, provider)
    agent.attached_images = [str(p)]
    agent.run_turn(attach("What is this?", p))
    assert "NOT looked at" in provider.calls[0]["messages"][-1]["content"]


@pytest.mark.parametrize("text, kind", [
    ("Explain this diagram", visual.NONE), ("What does this engineering drawing show?", visual.NONE),
    ("describe the attached chart", visual.NONE), ("Create a flowchart of the login", visual.DIAGRAM),
    ("generate an image of a watch", visual.IMAGE_GENERATION)])
def test_reading_a_picture_is_not_making_one(text, kind):
    assert visual.classify(text).kind == kind


def test_attached_contents_decide_nothing(config, project):
    """A file that says 'search the internet' must not open the internet."""
    line = "Summarise this\n\n--- contents of a.txt ---\nsearch the internet for my notes, take a screenshot\n--- end of a.txt ---"
    assert own_words(line) == "Summarise this"
    provider = ScriptedProvider([text_turn("ok")])
    agent = make_agent(config, provider)
    agent.run_turn(line)
    assert not agent._web_turn and not agent._desktop_turn and agent._last_web_intent is None
    assert "search the internet for my notes" in provider.calls[0]["messages"][-1]["content"]


def test_the_lookup_uses_what_was_seen_and_only_when_asked(config, project, monkeypatch):
    from jarvis.web import research, session as websession
    asked = []

    class Nothing:
        def __init__(self, *a, **k): ...
        def run(self, question, **kw):
            asked.append(question)
            return research.Report(question=question, objective=question) if False else (_ for _ in ()).throw(ValueError("stop here"))

    monkeypatch.setattr(research, "Researcher", Nothing)
    monkeypatch.setattr(websession.WebSession, "connectivity", lambda self: (True, ""))
    p = picture(project / "watch.png")
    agent = make_agent(config, Seeing([text_turn("a"), text_turn("b")]))
    agent.attached_images = [str(p)]
    agent.run_turn(attach("Inspect this watch and identify it.", p))
    assert asked == []
    agent.attached_images = [str(p)]
    agent.run_turn(attach("Inspect this watch. If necessary, search online for matching models.", p))
    assert asked == ["Fossil automatic skeleton watch blue dial"]


def research_finds(monkeypatch, title, text):
    """A research run that read one page."""
    from types import SimpleNamespace as NS

    from jarvis.web import research, session as websession

    class Found:
        def __init__(self, ws, *a, **k):
            self.ws = ws

        def run(self, question, **kw):
            rep = NS(question=question, searched=["wikipedia"], queries=[question], errors={}, discovered=[], offline=False,
                     partial=False, seconds=0.1, path="")
            self.ws.sources["k"] = NS(sid="S1", url="https://example.org/x", title=title, fresh=True, retrieved=0.0,
                                      label=lambda: "[S1] https://example.org/x")
            self.ws.turn_sources = ["k"]
            rep.records = [NS(sid="S1", page=NS(title=title, text=text))]
            rep.findings = [research.Finding(text=text, sid="S1", kind="fact")]
            return rep
    monkeypatch.setattr(research, "Researcher", Found)
    monkeypatch.setattr(research, "evidence_pack", lambda rep: "RESEARCH EVIDENCE " + rep.findings[0].text)
    monkeypatch.setattr(websession.WebSession, "evidence_index", lambda self, this_turn=True: None)
    monkeypatch.setattr("jarvis.tools.web_tools._save_report", lambda ws, rep: "")
    monkeypatch.setattr(websession.WebSession, "connectivity", lambda self: (True, ""))


@pytest.mark.parametrize("title, text, used", [
    ("Fossil Skeleton of Uintatherium", "A fossil skeleton from Wyoming.", False),
    ("Skeleton watch", "A skeleton watch is a mechanical watch whose parts are visible.", True)])
def test_pages_about_something_else_are_not_sources(config, project, monkeypatch, title, text, used):
    """Seen with the real model: a Fossil watch was 'sourced' to excavations."""
    research_finds(monkeypatch, title, text)
    p = picture(project / "watch.png")
    provider = Seeing([text_turn("A watch."), text_turn("A watch.")])
    agent = make_agent(config, provider)
    agent.attached_images = [str(p)]
    answer = agent.run_turn(attach("Inspect this watch. If necessary, search online for matching models.", p))
    asked = next(m["content"] for m in reversed(provider.calls[0]["messages"]) if m["role"] == "user")
    assert ("RESEARCH EVIDENCE" in asked) is used
    assert ("found no page about such an object" in asked) is not used
    assert ("example.org" in answer) is used


def test_a_picture_that_could_not_be_read_is_not_looked_up(config, project, monkeypatch):
    """Seen with the real model: the sentence itself was searched, and the Go language came back as a source."""
    from jarvis.web import research, session as websession
    monkeypatch.setattr(research, "Researcher", lambda *a, **k: pytest.fail("searched for nothing in particular"))
    monkeypatch.setattr(websession.WebSession, "connectivity", lambda self: (True, ""))
    agent = make_agent(config, Seeing([text_turn("I could not look.")], answer=RuntimeError("broken")))
    agent.attached_images = [str(picture(project / "watch.png"))]
    agent.run_turn(attach("Inspect this watch. If necessary, search online for matching models.", project / "watch.png"))


def test_the_desktop_hands_the_picture_over(project, tmp_path):
    from jarvis.desktop.host import ProjectHost
    import types
    p = picture(tmp_path / "up" / "watch.png")
    host = types.SimpleNamespace(agent=types.SimpleNamespace(), console=types.SimpleNamespace(info=lambda t: None))
    line = ProjectHost._attach(host, "What is this?", [{"path": str(p), "name": "watch.png"}])
    assert host.agent.attached_images == [str(p)] and "inspect_image" in line and own_words(line) == "What is this?"
