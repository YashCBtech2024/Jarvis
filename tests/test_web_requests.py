"""What a web request in the user's own words leads to: the query, permission, links, the report's folder.

Each case comes from one conversation in which Jarvis said it had no tools, searched an empty cache again and again
and never opened the link it was given. The sites here are local; the live run is in the acceptance report."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from jarvis.folders import named_folder
from jarvis.web import mode, search
from jarvis.web.research import objective_of
from test_agent_loop import ScriptedProvider, make_agent, text_turn, tool_turn
from test_web import make_config, make_session, site, tool_ctx  # noqa: F401  (site: fixture)

ASK = ("Research the working principle of a regenerative braking system. Use reliable sources, compare at least three "
       "sources, and create a short report in my test folder with citations.")
PMC = "https://pmc.ncbi.nlm.nih.gov/articles/PMC11080741/"


# -- the query ----------------------------------------------------------------------------------

def test_instructions_are_not_searched_for():
    assert objective_of(ASK) == "the working principle of a regenerative braking system"
    assert search.sources_wanted(ASK) == 3
    for q in search.plan_queries(objective_of(ASK)):
        assert not {"report", "folder", "citations", "sources", "reliable", "three"} & set(q.lower().split())
    assert search.broader_query(objective_of(ASK)) == "a regenerative braking system"
    assert search.is_technical(objective_of(ASK))


@pytest.mark.parametrize("text, subject", [
    ("Compare hydrogen and kerosene turbofans and save the comparison to a file", "Compare hydrogen and kerosene turbofans"),
    ("Research solid state batteries using at least 3 reliable sources", "Research solid state batteries"),
    ("Explain and compare the Otto and Diesel cycles", "Explain and compare the Otto and Diesel cycles"),
    ("What is the yield strength of 6061-T6? Cite your sources.", "What is the yield strength of 6061-T6"),
    ("Explain how a heat pump works in two sentences.", "Explain how a heat pump works"),
    ("What is a planetary gearbox? Answer briefly in 3 bullet points.", "What is a planetary gearbox"),
    ("Describe heat pumps in a short paragraph", "Describe heat pumps"),
    ("Losses in four bar linkages", "Losses in four bar linkages"),
    ("Write a report.", "Write a report.")])
def test_the_subject_survives(text, subject):
    assert search.subject_of(text) == subject


# -- when the internet is allowed ----------------------------------------------------------------

@pytest.mark.parametrize("text", ["You are free to use the net.", "You can use the internet", "ok use the internet",
                                  "you are allowed to use the web for this", "feel free to use the internet"])
def test_permission_continues_the_request_before_it(text):
    got = mode.intent(text)
    assert got.wants_web and got.continues


@pytest.mark.parametrize("text", ["the net force on the block", "You can use the net force equation", "do it without the internet",
                                  "do not use the net", "add https://example.com to the footer in index.html",
                                  "write a script that calls https://api.x.com/v1"])
def test_these_do_not_open_the_internet(text):
    assert not mode.intent(text).wants_web


@pytest.mark.parametrize("text", [f"{PMC}\nUse this link", PMC, f"here is one {PMC}", f"what about this paper: {PMC}"])
def test_a_link_is_a_request_to_open_it(text):
    got = mode.intent(text)
    assert got.kind == mode.OPEN and got.urls == (PMC,)


def test_permission_with_its_own_request_is_that_request():
    got = mode.intent("analyse the gearbox photo, you can use the internet")
    assert got.kind == mode.SEARCH and not got.continues


# -- the conversation that failed ------------------------------------------------------------------

@pytest.fixture
def talk(tmp_path, monkeypatch, site):
    """An agent whose research and links are recorded; pages come from the local site."""
    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "home"))
    (tmp_path / "Jarvis_Test").mkdir()
    cfg = make_config(tmp_path, memory_enabled=False)

    def start(turns, finds=True):
        provider = ScriptedProvider(turns)
        agent = make_agent(cfg, provider)
        asked = []

        def research(ws, user_text, kind, about=""):
            asked.append(user_text)
            if not finds:
                return ""
            agent._web_researched = agent._web_preanswer = True
            return "[Jarvis already researched this.]\n- It recovers energy [S1]."
        monkeypatch.setattr(agent, "_preresearch", research)
        return SimpleNamespace(agent=agent, provider=provider, asked=asked, root=tmp_path)
    return start


def test_permission_runs_the_earlier_request(talk):
    t = talk([text_turn("I have no tools for this."), text_turn("It recovers energy [S1].")] + [text_turn("x")] * 3)
    t.agent.config.set("web_preresearch", False)
    t.agent.run_turn("Explain the working principle of a regenerative braking system.")
    assert t.asked == [] and not t.agent._web_turn
    t.agent.config.set("web_preresearch", True)
    t.agent.run_turn("You are free to use the net.")
    assert t.asked == ["Explain the working principle of a regenerative braking system."]
    request = [m for m in t.provider.calls[1]["messages"] if m["role"] == "user"][-1]["content"]
    assert "continues the user's earlier request" in request and "regenerative braking" in request
    assert "web_search" in {s["function"]["name"] for s in t.provider.calls[1]["tools"]}


def test_a_link_is_opened_before_the_model_answers(talk, site):
    t = talk([text_turn("first"), text_turn("second")])
    t.agent.run_turn("Explain how the test engine works in detail")
    t.agent.run_turn(f"{site}/specs.html\nUse this link")
    last = t.provider.calls[1]["messages"][-1]
    assert last["role"] == "tool" and last["tool_name"] == "web_fetch" and "[S1]" in last["content"]
    assert "test engine works" in [m for m in t.provider.calls[1]["messages"] if m["role"] == "user"][-1]["content"]


def test_a_dead_link_gives_the_exact_reason(talk, site):
    t = talk([text_turn("a")])
    t.agent.run_turn(f"{site}/gone.html")
    assert "404" in t.provider.calls[0]["messages"][-1]["content"]


def test_a_pdf_link_is_read(talk, site):
    t = talk([text_turn("a")])
    t.agent.run_turn(f"read {site}/doc.pdf")
    got = t.provider.calls[0]["messages"][-1]["content"]
    assert "PDF, text of" in got and "use web_download" not in got


def test_the_report_goes_to_the_folder_that_was_meant(talk):
    report = "# Regenerative braking\n\nIt recovers energy [S1].\n\n[S1] https://example.org/a"
    t = talk([text_turn("It recovers energy [S1]."),                                     # an answer, and no file
              tool_turn("write_file", {"path": "Jarvis_Test/regenerative-braking.md", "content": report}),
              text_turn("Saved.")] + [text_turn("Saved.")] * 4)
    t.agent.run_turn(ASK)
    assert '"Jarvis_Test" in the project (it exists)' in t.provider.calls[0]["messages"][-1]["content"]
    assert "none was written" in t.provider.calls[1]["messages"][-1]["content"]
    assert (t.root / "Jarvis_Test" / "regenerative-braking.md").read_text(encoding="utf-8") == report


def test_a_saved_report_is_not_asked_for_twice(talk):
    t = talk([tool_turn("write_file", {"path": "Jarvis_Test/a.md", "content": "x [S1] https://example.org"})]
             + [text_turn("Saved.")] * 4)
    t.agent.run_turn(ASK)
    assert not any("none was written" in str(m.get("content")) for m in t.agent.messages)


# -- the saved pages, links, and the open-access copy ------------------------------------------------

def test_an_empty_cache_says_nothing_about_the_internet(tmp_path, monkeypatch):
    from jarvis.tools.web_tools import WebCacheSearch
    ws = make_session(tmp_path, monkeypatch)
    ws.begin_turn()
    ctx = tool_ctx(ws)
    first = WebCacheSearch().run(ctx, {"query": "regenerative braking"})
    assert "says nothing about what is online" in first.content and "send a link" in first.content
    second = WebCacheSearch().run(ctx, {"query": "energy recovery in brakes"})
    assert not second.ok and "Do not search the saved pages again" in second.content
    ws.begin_turn()
    assert ws.open_turn("test")
    assert "use web_search" in WebCacheSearch().run(ctx, {"query": "brakes"}).content


def test_a_captcha_is_left_alone_and_the_public_api_is_used(tmp_path, monkeypatch):
    ws = make_session(tmp_path, monkeypatch)
    ws.begin_turn()
    ws.open_turn("test")
    words = "Regenerative braking turns kinetic energy into electrical energy through the motor. " * 12
    article = [{"documents": [{"passages": [
        {"infons": {"section_type": "TITLE", "year": "2024", "article-id_doi": "10.1/x"}, "text": "Braking control"},
        {"infons": {"section_type": "INTRO", "type": "title_1"}, "text": "Introduction"},
        {"infons": {"section_type": "INTRO", "type": "paragraph"}, "text": words},
        {"infons": {"section_type": "REF"}, "text": "A reference"}]}]}]
    asked = []

    def get(url, **kw):
        asked.append(url)
        if "BioC_json" in url:
            return SimpleNamespace(json=lambda: article)
        html = "<html><title>Just a moment...</title><body><p>Checking your browser. Verify you are human.</p></body></html>"
        return SimpleNamespace(content_type="text/html", content=html.encode(), text=html, final_url=url, status=200)
    monkeypatch.setattr(ws.fetcher, "get", get)
    monkeypatch.setattr(ws, "browser_open", lambda url: pytest.fail("a CAPTCHA must not be opened in the browser"))
    res = ws.fetch_page(PMC)
    assert res.page.title == "Braking control" and "kinetic energy" in res.page.text and "A reference" not in res.page.text
    assert "CAPTCHA" in res.note and len(asked) == 2 and res.page.published == "2024"
    article[0]["documents"] = []                              # not open access: the block is reported, nothing invented
    res = ws.fetch_page(PMC)
    assert res.page.blocked_reason


def test_folders(tmp_path):
    for name in ("Jarvis_Test", "tests", "reports"):
        (tmp_path / name).mkdir()
    (tmp_path / "tests" / "test_a.py").write_text("")
    assert named_folder(ASK, tmp_path) == ("Jarvis_Test", True)
    assert named_folder("save it in the Jarvis Test folder", tmp_path) == ("Jarvis_Test", True)
    assert named_folder("save to the tests folder", tmp_path) == ("tests", True)
    assert named_folder("put it in a folder called Brakes", tmp_path) == ("Brakes", False)
    assert named_folder("what is in this folder", tmp_path) is None


def test_research_that_found_nothing_is_not_kept_as_a_report(tmp_path, monkeypatch):
    from jarvis.tools.web_tools import _save_report
    ws = make_session(tmp_path, monkeypatch)
    rep = SimpleNamespace(objective="x", question="x", markdown="# x", started=0, records=[], path="")
    _save_report(ws, rep)
    assert ws.store.search_reports("x", 3) == []


# -- the saved report -------------------------------------------------------------------------------

@pytest.fixture
def read_two(tmp_path):
    from jarvis.web.session import SourceRef
    ws = make_session(tmp_path)
    for n, name in ((1, "one"), (2, "two")):
        ws.sources[f"k{n}"] = SourceRef(f"S{n}", f"https://example.org/{name}", f"Page {name}", 0.0, True, "web")
        ws.turn_sources.append(f"k{n}")
    return ws


@pytest.mark.parametrize("own_list", ["", "\n\n---\n*Sources: [S1] Wikipedia, [S2] MDPI, [S9] nobody*",
                                      "\n\n## Sources\n- [S1] Wikipedia\n- [S2] MDPI\n", "\n\n**References:**\n[S1] Wikipedia"])
def test_a_saved_report_gets_the_addresses(read_two, own_list):
    """Seen with the real model: told that Jarvis adds the addresses, it saved a report without any."""
    body, full = read_two.with_sources("# Report\n\nSources of energy: many.\n\nIt brakes [S1]. It charges [S1, S2]." + own_list)
    assert body == "# Report\n\nSources of energy: many.\n\nIt brakes [S1]. It charges [S1, S2]."
    assert full.count("https://example.org/one") == full.count("https://example.org/two") == 1
    assert full.count("## Sources") == 1 and "S9" not in full and "*Sources:" not in full


def test_a_complete_list_is_kept_and_a_partial_one_completed(read_two):
    whole = "A [S1]. B [S2].\n\n## Sources\n- [S1] https://example.org/one\n- [S2] https://example.org/two\n"
    assert read_two.with_sources(whole)[1] == whole
    part = read_two.with_sources("A [S1]. B [S2].\n\n## Sources\n- [S1] https://example.org/one\n")[1]
    assert part.count("https://example.org/one") == 1 and part.count("https://example.org/two") == 1
    plain = "Notes without marks."
    assert read_two.with_sources(plain)[1] == plain
    assert "https://example.org/two" in read_two.with_sources(plain, always=True)[1]


def test_sources_named_without_brackets_and_those_only_read(read_two):
    """Seen with the real model: "**S2** gives another approach", and S2 was missing from the list."""
    full = read_two.with_sources("A [S1].\n\n- **S2** gives another approach")[1]
    assert "https://example.org/two" in full and "Also read" not in full
    full = read_two.with_sources("A [S1].", wanted=3)[1]
    assert full.index("## Sources") < full.index("example.org/one") < full.index("Also read, not cited") < full.index("example.org/two")
    assert "example.org/two" not in read_two.with_sources("A [S1].", wanted=1)[1]


def test_the_agent_completes_the_file_it_saves(talk, read_two):
    t = talk([text_turn("ok")])
    t.agent._web_session = read_two
    args = {"path": "Jarvis_Test/r.md", "content": "It brakes [S1]."}
    t.agent._complete_report(args)
    assert "https://example.org/one" in args["content"] and t.agent._report_text == "It brakes [S1]."
    code = {"path": "a.py", "content": "x = 1  # [S1]"}
    t.agent._complete_report(code)
    assert code["content"] == "x = 1  # [S1]"


@pytest.mark.parametrize("text, continues", [("Use this link {u}", True), ("{u}", True), ("try this one {u}", True),
                                             ("Read {u} and summarise it", False), ("what is {u} about", False)])
def test_a_link_with_its_own_request_does_not_repeat_the_last_one(talk, site, text, continues):
    """Seen with the real model: after a dead link it answered the previous question again."""
    t = talk([text_turn("a"), text_turn("b"), text_turn("c")])
    t.agent.run_turn("Explain how regenerative braking works in two sentences.")
    t.agent.run_turn(text.format(u=site + "/missing"))
    asked = next(m["content"] for m in reversed(t.provider.calls[1]["messages"]) if m["role"] == "user" and "/missing" in m["content"])
    assert ("continues the user's earlier request" in asked) is continues


def test_naming_the_address_that_failed_is_not_inventing_a_source(read_two):
    assert read_two.citation_problems("https://example.org/dead does not exist")
    read_two.named_urls.add("https://example.org/dead")
    assert not read_two.citation_problems("https://example.org/dead does not exist")
