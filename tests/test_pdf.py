"""Reading PDFs: the text path, the visual path, and honest failures.

The fixtures (tests/fixtures/pdf, built by make_fixtures.py) cover an ordinary
text PDF, a mixed text + diagram + ruled-table PDF, a scanned page, a
password-protected file, a damaged file and a file that is not a PDF.

Most tests use a fake vision model that records what it was shown, so the
pipeline is checked exactly. One test runs the real local vision model and is
skipped when the projector is not installed.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

pdfium = pytest.importorskip("pypdfium2", reason="PDF support needs pypdfium2")

from jarvis import pdf as pdfmod  # noqa: E402
from jarvis.config import DEFAULTS, Config  # noqa: E402
from jarvis.providers.llamacpp import LlamaCppProvider, find_models, find_projector  # noqa: E402
from jarvis.tools import default_registry  # noqa: E402
from jarvis.tools.base import ToolContext  # noqa: E402
from test_agent_loop import ScriptedProvider, make_agent, text_turn, tool_turn  # noqa: E402

FIX = Path(__file__).parent / "fixtures" / "pdf"


class FakeVision:
    """A provider that can see: records every image and prompt it is given."""

    supports_vision = True
    default_model = "fake-vision"

    def __init__(self, answer="[Diagram: Battery (48 V) -> DC Chopper (PWM) -> DC Motor (1.5 kW)]"):
        self.answer = answer
        self.seen: list[tuple[bytes, str]] = []

    def look(self, images, prompt, **kw):
        self.seen.append((images[0], prompt))
        return self.answer, {"prompt_tokens": 700, "completion_tokens": 40, "finish": "stop"}


class Blind:
    supports_vision = False
    default_model = "text-only"

    def vision_status(self):
        return "no vision projector for text-only.gguf in ml/models"


def run_tool(root: Path, args: dict, provider=None, home: Path | None = None, monkeypatch=None):
    if monkeypatch is not None and home is not None:
        monkeypatch.setenv("JARVIS_HOME", str(home))
    agent = type("A", (), {"provider": provider})()
    ctx = ToolContext(config=Config(dict(DEFAULTS), root), project_root=root, agent=agent)
    return default_registry().get("read_pdf").run(ctx, args)


@pytest.fixture
def pdfs(tmp_path, monkeypatch):
    root = tmp_path / "proj"
    shutil.copytree(FIX, root)
    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "home"))
    return root


# -- what kind of PDF ---------------------------------------------------------------------------


@pytest.mark.parametrize("name,kind", [
    ("text.pdf", pdfmod.TEXT), ("mixed.pdf", pdfmod.MIXED), ("scanned.pdf", pdfmod.SCANNED),
    ("encrypted.pdf", pdfmod.ENCRYPTED), ("corrupted.pdf", pdfmod.CORRUPTED),
    ("not_a_pdf.pdf", pdfmod.NOT_PDF),
])
def test_each_kind_of_pdf_is_told_apart(name, kind):
    report, _ = pdfmod.analyse(FIX / name)
    assert report.kind == kind


def test_no_text_is_not_mistaken_for_a_password():
    """A scan has zero extractable text and is NOT encrypted; an encrypted file is."""
    scan, _ = pdfmod.analyse(FIX / "scanned.pdf")
    assert scan.kind == pdfmod.SCANNED and "password" not in scan.note
    locked, _ = pdfmod.analyse(FIX / "encrypted.pdf")
    assert locked.kind == pdfmod.ENCRYPTED and "password" in locked.problem
    opened, _ = pdfmod.analyse(FIX / "encrypted.pdf", password="jarvis")
    assert opened.kind == pdfmod.TEXT and "Electric Vehicle Batteries" in opened.pages[0].text
    wrong, _ = pdfmod.analyse(FIX / "encrypted.pdf", password="nope")
    assert wrong.kind == pdfmod.ENCRYPTED and "wrong" in wrong.problem


def test_only_pages_with_visual_content_are_flagged():
    report, _ = pdfmod.analyse(FIX / "mixed.pdf")
    flags = {p.number: p for p in report.pages}
    assert flags[1].needs_visual and flags[1].pictures == 1          # the diagram picture
    assert flags[2].needs_visual and "drawn" in flags[2].reason      # ruled table and lines
    assert not flags[3].needs_visual                                 # text only: never rendered


def test_headings_and_reading_order_come_from_the_text_layer():
    report, _ = pdfmod.analyse(FIX / "text.pdf")
    first = report.pages[0].text.splitlines()
    assert first[0] == "## Electric Vehicle Batteries"
    assert "battery management system" in " ".join(report.pages[0].text.split())
    assert report.pages[1].text.startswith("## Charging")


# -- the tool ---------------------------------------------------------------------------------


def test_a_text_pdf_is_read_without_the_vision_model(pdfs):
    eyes = FakeVision()
    res = run_tool(pdfs, {"path": "text.pdf"}, eyes)
    assert res.ok and not eyes.seen
    assert "=== Page 1 ===" in res.content and "=== Page 2 ===" in res.content
    assert "on-board charger converts ac" in res.content.lower()


def test_a_figure_is_read_together_with_the_paragraph_around_it(pdfs):
    eyes = FakeVision()
    res = run_tool(pdfs, {"path": "mixed.pdf"}, eyes)
    assert res.ok and len(eyes.seen) == 2                         # pages 1 and 2, not 3
    img, prompt = eyes.seen[0]
    assert img.startswith(b"\x89PNG")
    assert "duty cycle" in prompt.lower()                         # the page's own text goes with its picture
    assert "do not repeat that text" in prompt
    page1 = res.content.split("=== Page 2 ===")[0]
    assert "[Selectable text]" in page1 and "Read from the page image" in page1
    assert page1.index("[Selectable text]") < page1.index("DC Chopper (PWM)")   # same page block
    meta = res.metadata["pdf"]
    assert meta["kind"] == "mixed" and [p["page"] for p in meta["pages"] if p["views"]] == [1, 2]


def test_a_scanned_page_is_transcribed_and_cached(pdfs):
    eyes = FakeVision("Lab note 7 - Induction motor\nNs = 120 f / P")
    res = run_tool(pdfs, {"path": "scanned.pdf"}, eyes)
    assert res.ok and len(eyes.seen) == 1
    assert "Transcribe ALL of it" in eyes.seen[0][1]
    assert "Ns = 120 f / P" in res.content
    again = run_tool(pdfs, {"path": "scanned.pdf"}, eyes)
    assert len(eyes.seen) == 1 and "(cached)" in again.summary     # no second look


def test_a_transcribed_page_is_reused_for_every_question(pdfs):
    """A real follow-up question re-read a cached 3-page scan for 219 s."""
    eyes = FakeVision()
    run_tool(pdfs, {"path": "scanned.pdf"}, eyes)
    again = run_tool(pdfs, {"path": "scanned.pdf", "question": "what is the slip?"}, eyes)
    assert len(eyes.seen) == 1 and "(cached)" in again.summary


def test_a_question_about_figures_reaches_the_vision_model(pdfs):
    eyes = FakeVision()
    run_tool(pdfs, {"path": "mixed.pdf", "pages": "1", "question": "what is the motor rating?"}, eyes)
    assert "what is the motor rating?" in eyes.seen[0][1]
    run_tool(pdfs, {"path": "mixed.pdf", "pages": "1"}, eyes)               # the reading with the question
    assert len(eyes.seen) == 2                                              # is not reused without it
    run_tool(pdfs, {"path": "mixed.pdf", "pages": "1", "question": "and the voltage?"}, eyes)
    assert len(eyes.seen) == 2                                              # the general one is


def test_without_a_vision_model_unread_pages_are_said_out_loud(pdfs):
    res = run_tool(pdfs, {"path": "scanned.pdf"}, Blind())
    assert res.ok
    assert "VISION NOT USED" in res.content and "NOTHING on them was read" in res.content
    assert "no vision projector" in res.content
    assert res.metadata["pdf"]["unread"] == [1] and "UNREAD" in res.summary


def test_text_pages_still_read_when_there_is_no_vision(pdfs):
    res = run_tool(pdfs, {"path": "mixed.pdf"}, Blind())
    assert "DC Motor Drive" in res.content
    assert "pictures and diagrams were not looked at" in res.content


def test_failures_explain_the_actual_limitation(pdfs):
    locked = run_tool(pdfs, {"path": "encrypted.pdf"}, FakeVision())
    assert not locked.ok and "password-protected" in locked.content
    assert run_tool(pdfs, {"path": "encrypted.pdf", "password": "jarvis"}, FakeVision()).ok
    broken = run_tool(pdfs, {"path": "corrupted.pdf"}, FakeVision())
    assert not broken.ok and "damaged" in broken.content
    fake = run_tool(pdfs, {"path": "not_a_pdf.pdf"}, FakeVision())
    assert not fake.ok and "not a PDF" in fake.content


def test_pages_can_be_chosen_and_visual_forced_or_skipped(pdfs):
    eyes = FakeVision()
    res = run_tool(pdfs, {"path": "mixed.pdf", "pages": "3"}, eyes)
    assert "=== Page 3 ===" in res.content and "=== Page 1 ===" not in res.content and not eyes.seen
    run_tool(pdfs, {"path": "mixed.pdf", "pages": "3", "visual": "always"}, eyes)
    assert len(eyes.seen) == 1
    run_tool(pdfs, {"path": "mixed.pdf", "visual": "never"}, eyes)
    assert len(eyes.seen) == 1


def test_a_landscape_spread_is_read_as_two_halves(tmp_path):
    """A photographed two-page notebook spread: each half at full detail."""
    from PIL import Image
    doc = pdfium.PdfDocument.new()
    page = doc.new_page(842, 595)
    img = pdfium.PdfImage.new(doc)
    img.set_bitmap(pdfium.PdfBitmap.from_pil(Image.new("RGB", (1400, 1000), "white")))
    img.set_matrix(pdfium.PdfMatrix().scale(842, 595))
    page.insert_obj(img)
    page.gen_content()
    path = tmp_path / "spread.pdf"
    doc.save(path)
    report, opened = pdfmod.analyse(path)
    assert report.kind == pdfmod.SCANNED
    views = pdfmod.views_for(opened, report.pages[0])
    assert [v.label for v in views] == ["1, left half", "1, right half"]
    assert views[0].size == (700, 1000)                     # the photo's own pixels, not a re-render


def test_read_file_points_at_read_pdf(pdfs):
    ctx = ToolContext(config=Config(dict(DEFAULTS), pdfs), project_root=pdfs)
    res = default_registry().get("read_file").run(ctx, {"path": "text.pdf"})
    assert "use read_pdf" in res.content


def test_the_agent_answers_from_both_text_and_picture(config, project):
    shutil.copy(FIX / "mixed.pdf", project / "notes.pdf")
    provider = ScriptedProvider([tool_turn("read_pdf", {"path": "notes.pdf"}),
                                 text_turn("Page 1: the chopper feeds the 1.5 kW motor.")])
    provider.supports_vision = True
    eyes = FakeVision()
    provider.look = eyes.look
    agent = make_agent(config, provider)
    agent.run_turn("what drives the motor in notes.pdf?")
    tool_msgs = [m["content"] for m in agent.messages if m.get("role") == "tool"]
    assert "DC Chopper (PWM)" in tool_msgs[0] and "duty cycle" in tool_msgs[0]


def test_questions_about_a_documents_diagram_are_not_drawing_requests():
    from jarvis.brain.visual import classify
    assert classify("In notes.pdf, which sources feed the converter in the block diagram?").kind == "none"
    assert classify("explain the flowchart in the attached PDF").kind == "none"
    assert classify("draw a block diagram of the hybrid system from notes.pdf").kind == "diagram"


def test_streamed_text_is_decoded_as_utf8():
    """llama-server's text/event-stream has no charset; requests then assumed
    ISO-8859-1 and an arrow reached the user (and the model's history) as 'â'."""
    import io
    import requests
    from jarvis.providers.base import TurnDone
    from jarvis.providers.openai_compat import OpenAICompatProvider
    body = ('data: {"choices":[{"delta":{"content":"Battery \u2192 Inverter, N \u221d f, \u03a6"}}]}\n\n'
            "data: [DONE]\n\n").encode("utf-8")
    resp = requests.models.Response()
    resp.status_code = 200
    resp.headers["Content-Type"] = "text/event-stream"
    resp.raw = io.BytesIO(body)
    resp.encoding = requests.utils.get_encoding_from_headers(resp.headers)   # as requests does
    assert resp.encoding == "ISO-8859-1"
    p = OpenAICompatProvider("http://127.0.0.1:1/v1")
    p._session.post = lambda *a, **k: resp
    done = [e for e in p.stream([{"role": "user", "content": "hi"}]) if isinstance(e, TurnDone)][0]
    assert done.text == "Battery \u2192 Inverter, N \u221d f, \u03a6"


# -- the vision projector -------------------------------------------------------------------


def test_a_projector_is_paired_by_model_name_and_never_listed_as_a_model(tmp_path):
    (tmp_path / "qwen3.5-4b-instruct-q4_k_m.gguf").write_bytes(b"GGUF" + b"\0" * 2000)
    (tmp_path / "qwen2.5-coder-1.5b-instruct-q4_k_m.gguf").write_bytes(b"GGUF" + b"\0" * 1000)
    (tmp_path / "mmproj-Qwen3.5-4B-BF16.gguf").write_bytes(b"GGUF" + b"\0" * 9000)
    names = [p.name for p in find_models(tmp_path)]
    assert not any(n.startswith("mmproj") for n in names)
    assert find_projector(tmp_path / "qwen3.5-4b-instruct-q4_k_m.gguf").name == "mmproj-Qwen3.5-4B-BF16.gguf"
    assert find_projector(tmp_path / "qwen2.5-coder-1.5b-instruct-q4_k_m.gguf") is None


def test_the_projector_stays_in_ram_unless_asked(tmp_path):
    model = tmp_path / "qwen3.5-4b-x.gguf"
    model.write_bytes(b"GGUF")
    proj = tmp_path / "mmproj-qwen3.5-4b.gguf"
    proj.write_bytes(b"GGUF")
    exe = tmp_path / "llama-server.exe"
    exe.write_bytes(b"")
    p = LlamaCppProvider(model, server_path=exe, projector=proj)
    cmd = p.command()
    assert cmd[cmd.index("--mmproj") + 1] == str(proj) and "--no-mmproj-offload" in cmd
    assert p.supports_vision
    assert "--no-mmproj-offload" not in LlamaCppProvider(model, server_path=exe, projector=proj,
                                                        projector_on_gpu=True).command()
    blind = LlamaCppProvider(model, server_path=exe)
    assert "--mmproj" not in blind.command() and not blind.supports_vision


# -- desktop ----------------------------------------------------------------------------------


def test_desktop_previews_pdf_pages_and_sends_the_pages_read(tmp_path, monkeypatch):
    from jarvis.desktop.server import DesktopApp, DesktopServer
    from jarvis.repo import close_all
    from test_repo_index import make_repo

    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "home"))
    provider = ScriptedProvider([tool_turn("read_pdf", {"path": "docs/mixed.pdf"}),
                                 text_turn("See page 1.")])
    eyes = FakeVision()
    provider.supports_vision, provider.look = True, eyes.look
    app = DesktopApp(provider_factory=lambda config, console: provider,
                     config_overrides={"permission_mode": "yolo", "memory_enabled": False}, watch_interval=0.2)
    srv = DesktopServer(app)
    srv.start()
    try:
        from test_desktop_server import Client
        c = Client(app, srv)
        root = make_repo(tmp_path / "shop")
        (root / "docs").mkdir()
        shutil.copy(FIX / "mixed.pdf", root / "docs" / "mixed.pdf")
        assert c.post("/api/project/open", {"path": str(root)})["ok"]
        c.wait(lambda: c.get("/api/status")["agent"] == "ready", what="agent")
        mark = c.prompt("read docs/mixed.pdf")
        results = [d for _, k, d in c.events({"tool_result"}, mark) if d["name"] == "read_pdf"]
        pdf = results[0]["pdf"]
        assert pdf["kind"] == "mixed" and pdf["page_count"] == 3
        assert [p["page"] for p in pdf["pages"] if p["views"]] == [1, 2]

        status, body, headers = c.call("/api/pdf-page?path=docs/mixed.pdf&page=2&w=300")
        assert status == 200 and body.startswith(b"\x89PNG") and headers["Content-Type"] == "image/png"
        assert c.call("/api/pdf-page?path=docs/mixed.pdf&page=9")[0] == 400        # no such page
        assert c.call("/api/pdf-page?path=shop/models.py&page=1")[0] == 400        # PDFs only
        outside = tmp_path / "outside.pdf"
        shutil.copy(FIX / "text.pdf", outside)
        assert c.call(f"/api/pdf-page?path={outside}&page=1")[0] == 400           # not the project
        assert c.call("/api/pdf-page?path=docs/mixed.pdf&page=1", token=False)[0] == 401
    finally:
        srv.stop()
        close_all()


def test_an_attached_pdf_is_handed_to_read_pdf(tmp_path, monkeypatch):
    from jarvis.desktop.host import ProjectHost
    att = tmp_path / "notes.pdf"
    shutil.copy(FIX / "scanned.pdf", att)
    host = ProjectHost.__new__(ProjectHost)

    class Con:
        def info(self, *a, **k):
            pass
    host.console = Con()
    line = ProjectHost._attach(host, "summarise this", [{"path": str(att), "name": "notes.pdf"}])
    assert "read_pdf" in line and str(att) in line and "binary" not in line


# -- the real model -----------------------------------------------------------------------------


def _real_provider():
    found = [m for m in find_models(Path.cwd()) if find_projector(m)]
    return found[0] if found else None


@pytest.mark.skipif(_real_provider() is None, reason="no model with a vision projector in ml/models")
def test_real_vision_model_reads_the_diagram_in_a_mixed_pdf(tmp_path, monkeypatch):
    """The installed Qwen3.5 + projector reads labels that exist only as pixels."""
    model = _real_provider()
    prov = LlamaCppProvider(model, projector=find_projector(model), n_ctx=8192,
                            cache_type="q8_0", log_path=tmp_path / "server.log")
    try:
        prov.start()
        root = tmp_path / "p"
        root.mkdir()
        shutil.copy(FIX / "mixed.pdf", root / "mixed.pdf")
        res = run_tool(root, {"path": "mixed.pdf", "pages": "1"}, prov, tmp_path / "home", monkeypatch)
    finally:
        prov.stop()
    text = res.content.lower()
    assert res.ok and "read from the page image" in text
    for label in ("battery", "chopper", "motor", "48"):
        assert label in text, label
