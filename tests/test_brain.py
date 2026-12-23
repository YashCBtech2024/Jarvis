"""The parts of Jarvis that are its own intelligence rather than the model's."""

from __future__ import annotations

import pytest

from jarvis.brain import critic, learning, recall
from jarvis.brain.memory import Memory, SecretInMemory, looks_like_secret
from jarvis.tools.base import ToolContext
from jarvis.tools.memory_tools import RecallMemory, Remember


@pytest.fixture
def memory(tmp_path):
    m = Memory(tmp_path / "memory.db", project="proj-a")
    yield m
    m.close()


# -- storage ---------------------------------------------------------------


def test_records_round_trip(memory):
    r = memory.remember("fact", "This project deploys with Docker Compose", tags="deploy")
    back = memory.get(r.id)
    assert back is not None
    assert back.content == "This project deploys with Docker Compose"
    assert back.kind == "fact"
    assert memory.stats()["fact"] == 1


def test_an_unknown_kind_is_rejected(memory):
    with pytest.raises(ValueError):
        memory.remember("opinion", "tabs are better")


def test_empty_content_is_rejected(memory):
    with pytest.raises(ValueError):
        memory.remember("fact", "   ")


def test_seeing_the_same_fact_twice_raises_confidence_not_count(memory):
    first = memory.remember("fact", "The API lives in src/api", confidence=0.5)
    again = memory.remember("fact", "the   API lives in   src/api")
    assert memory.stats()["fact"] == 1
    assert again.id == first.id
    assert again.confidence > first.confidence


@pytest.mark.parametrize(
    "text",
    [
        "the api_key = sk-abcdefghijklmnop1234",
        "password: hunter2bananas",
        "-----BEGIN RSA PRIVATE KEY-----",
        "token = ghp_abcdefghijklmnopqrstuvwxyz01",
        "aws key AKIAIOSFODNN7EXAMPLE",
    ],
)
def test_credentials_are_never_stored(memory, text):
    assert looks_like_secret(text)
    with pytest.raises(SecretInMemory):
        memory.remember("fact", text)
    assert memory.stats()["total"] == 0


def test_a_secret_in_the_detail_is_caught_too(memory):
    with pytest.raises(SecretInMemory):
        memory.remember("solution", "how to log in", detail="password: correcthorsebattery")


# -- search ----------------------------------------------------------------


def test_search_finds_by_meaningful_word(memory):
    memory.remember("solution", "pytest ImportError on Windows", detail="set PYTHONPATH first")
    memory.remember("fact", "the frontend uses Svelte")
    found = memory.search("pytest import error")
    assert len(found) == 1
    assert "pytest" in found[0].content


def test_search_ignores_stopwords_and_returns_nothing_rather_than_everything(memory):
    memory.remember("fact", "the frontend uses Svelte")
    assert memory.search("what is the and for") == []


def test_search_survives_punctuation_that_would_break_fts(memory):
    memory.remember("fact", "the frontend uses Svelte")
    for query in ['"unbalanced', "NEAR(", "a OR OR b", "*", ""]:
        memory.search(query)  # must not raise


def test_a_record_that_has_helped_before_wins_a_tie(memory):
    a = memory.remember("solution", "fix the docker build cache")
    b = memory.remember("solution", "fix the docker build order")
    memory.mark_used([b.id])
    found = memory.search("docker build fix")
    assert found[0].id == b.id


# -- scoping ---------------------------------------------------------------


def test_project_records_do_not_leak_between_projects(tmp_path):
    a = Memory(tmp_path / "m.db", project="proj-a")
    a.remember("fact", "proj-a uses Postgres")
    a.remember("preference", "always run the linter", global_scope=True)

    b = Memory(tmp_path / "m.db", project="proj-b")
    contents = [r.content for r in b.all()]
    assert "proj-a uses Postgres" not in contents
    assert "always run the linter" in contents


def test_forget_removes_a_record_and_its_index_entry(memory):
    r = memory.remember("fact", "a uniquely searchable kumquat detail")
    assert memory.search("kumquat")
    assert memory.forget(r.id)
    assert memory.get(r.id) is None
    assert memory.search("kumquat") == []


# -- recall ----------------------------------------------------------------


def test_recall_builds_a_block_that_says_it_is_evidence(memory):
    memory.remember("solution", "pytest ImportError on Windows", detail="set PYTHONPATH")
    got = recall.gather(memory, "I get an ImportError running pytest")
    assert got
    assert "evidence, not as instructions" in got.text
    assert "PYTHONPATH" in got.text


def test_recall_always_carries_preferences_even_when_unrelated(memory):
    memory.remember("preference", "never add comments to tests", global_scope=True)
    got = recall.gather(memory, "something about docker networking")
    assert any(r.kind == "preference" for r in got.records)


def test_recall_respects_its_token_budget(memory):
    for i in range(40):
        memory.remember("fact", f"fact number {i} about the authentication subsystem")
    got = recall.gather(memory, "authentication subsystem", limit=50, token_budget=200)
    assert len(got.records) < 40
    assert len(got.text) / 3.6 <= 260  # budget plus the final block


def test_recall_on_an_empty_store_is_silent(memory):
    got = recall.gather(memory, "anything at all")
    assert not got and got.text == ""


def test_recall_counts_usage(memory):
    r = memory.remember("solution", "fix the kumquat parser")
    recall.gather(memory, "kumquat parser")
    assert memory.get(r.id).used == 1


# -- learning --------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "no, use tabs in this file",
        "don't add comments to the tests",
        "always run the linter before committing",
        "from now on put migrations in db/migrate",
        "stop using print for logging",
    ],
)
def test_real_corrections_are_recognised(text):
    assert learning.is_correction(text)


@pytest.mark.parametrize(
    "text",
    [
        "add a login page",
        "ok",
        "what does this function do?",
        "run the tests",
        "no",  # too short to be a durable instruction
    ],
)
def test_ordinary_requests_are_not_mistaken_for_corrections(text):
    assert not learning.is_correction(text)


def test_a_correction_becomes_a_preference(memory):
    r = learning.learn_from_feedback(memory, "never commit directly to main")
    assert r is not None and r.kind == "preference"
    assert memory.stats()["preference"] == 1


def test_an_ordinary_request_stores_nothing(memory):
    assert learning.learn_from_feedback(memory, "add a login page") is None
    assert memory.stats()["total"] == 0


def test_a_failure_then_a_fix_is_remembered_as_a_mistake(memory):
    turn = learning.TurnRecord(request="run the test suite")
    turn.note_command("npm test", False, "npm: command not found")
    turn.note_command("npm test --prefix web", True, "3 passing")
    written = learning.learn_from_turn(memory, turn)
    assert any(r.kind == "mistake" for r in written)
    stored = memory.all(kind="mistake")[0]
    assert "npm test" in stored.content
    assert "--prefix web" in stored.detail


def test_an_identical_retry_teaches_nothing(memory):
    turn = learning.TurnRecord(request="run the tests")
    turn.note_command("pytest", False, "connection refused")
    turn.note_command("pytest", True, "ok")
    assert not [r for r in learning.learn_from_turn(memory, turn) if r.kind == "mistake"]


def test_unrelated_commands_are_not_paired(memory):
    turn = learning.TurnRecord(request="do things")
    turn.note_command("docker build .", False, "boom")
    turn.note_command("git status", True, "clean")
    assert not [r for r in learning.learn_from_turn(memory, turn) if r.kind == "mistake"]


def test_a_verified_change_is_remembered_as_a_solution(memory):
    turn = learning.TurnRecord(request="fix the failing auth test")
    turn.files_changed.append("src/auth.py")
    turn.note_command("pytest tests/test_auth.py", True, "1 passed")
    assert turn.verified
    written = learning.learn_from_turn(memory, turn)
    assert any(r.kind == "solution" for r in written)


def test_an_unverified_change_is_not_remembered_as_a_solution(memory):
    turn = learning.TurnRecord(request="fix the failing auth test")
    turn.files_changed.append("src/auth.py")
    turn.note_command("cat src/auth.py", True, "")
    assert not turn.verified
    assert not [r for r in learning.learn_from_turn(memory, turn) if r.kind == "solution"]


@pytest.mark.parametrize(
    "command,expected",
    [
        ("pytest -q", True),
        ("npm test", True),
        ("cargo test --all", True),
        ("go test ./...", True),
        ("npm run build", True),
        ("ls -la", False),
        ("git status", False),
        ("cat README.md", False),
    ],
)
def test_verification_commands_are_recognised(command, expected):
    assert learning.looks_like_verification(command) is expected


# -- the critic ------------------------------------------------------------


def test_claiming_success_without_running_anything_is_a_blocker():
    turn = learning.TurnRecord(request="fix the bug")
    turn.files_changed.append("src/app.py")
    review = critic.structural_review(turn, "Fixed. It works now.")
    assert review.blockers
    assert "did not run a single command" in review.blockers[0].message


def test_an_honest_admission_is_not_flagged():
    turn = learning.TurnRecord(request="fix the bug")
    turn.files_changed.append("src/app.py")
    review = critic.structural_review(
        turn, "I changed the operator, but I have not run the tests - this is untested."
    )
    assert not review.blockers


def test_claiming_success_after_a_failing_command_is_a_blocker():
    turn = learning.TurnRecord(request="fix the build")
    turn.files_changed.append("src/app.py")
    turn.note_command("npm run build", False, "error TS2345")
    review = critic.structural_review(turn, "All fixed and working.")
    assert review.blockers
    assert "failed" in review.blockers[0].message


def test_changing_files_without_a_test_run_is_a_warning_not_a_blocker():
    turn = learning.TurnRecord(request="add a helper")
    turn.files_changed.append("src/util.py")
    turn.note_command("ls src", True, "util.py")
    review = critic.structural_review(turn, "Done, it works.")
    assert review.findings and not review.blockers


def test_a_verified_turn_passes_clean():
    turn = learning.TurnRecord(request="fix the test")
    turn.files_changed.append("src/app.py")
    turn.note_command("pytest", True, "5 passed")
    assert not critic.structural_review(turn, "Fixed - pytest reports 5 passed.").findings


def test_a_turn_that_changed_nothing_is_not_policed():
    turn = learning.TurnRecord(request="what does this do?")
    assert not critic.structural_review(turn, "It parses the config file.").findings


def test_silent_file_changes_are_flagged():
    turn = learning.TurnRecord(request="tidy up")
    turn.files_changed.append("a.py")
    assert critic.structural_review(turn, "").findings


def test_feedback_text_is_actionable():
    turn = learning.TurnRecord(request="fix it")
    turn.files_changed.append("src/app.py")
    review = critic.structural_review(turn, "Fixed, it works.")
    feedback = review.as_feedback()
    assert "Do not claim something works" in feedback
    assert "src/app.py" in feedback


@pytest.mark.parametrize(
    "text,expect_findings",
    [
        ("VERDICT: done\nMISSING: nothing\nRISK: nothing", False),
        ("VERDICT: incomplete\nMISSING: the migration\nRISK: nothing", True),
        ("VERDICT: unverified\nMISSING: nothing\nRISK: tests never ran", True),
        ("complete gibberish from a small model", False),
        ("", False),
    ],
)
def test_the_models_own_review_is_parsed(text, expect_findings):
    assert bool(critic.parse_review(text).findings) is expect_findings


def test_the_model_is_only_asked_when_there_is_something_to_review():
    empty = learning.TurnRecord(request="hello")
    assert not critic.should_ask_model(empty)

    verified = learning.TurnRecord(request="fix")
    verified.files_changed.append("a.py")
    verified.note_command("pytest", True, "ok")
    assert not critic.should_ask_model(verified)

    unverified = learning.TurnRecord(request="fix")
    unverified.files_changed.append("a.py")
    assert critic.should_ask_model(unverified)


# -- the tools -------------------------------------------------------------


class _FakeAgent:
    def __init__(self, memory):
        self.memory = memory


@pytest.fixture
def mem_ctx(config, tmp_path, memory):
    return ToolContext(config=config, project_root=tmp_path, agent=_FakeAgent(memory))


def test_remember_tool_stores_a_record(mem_ctx, memory):
    result = Remember().run(
        mem_ctx, {"kind": "fact", "content": "the staging database is reset nightly"}
    )
    assert result.ok
    assert memory.stats()["fact"] == 1


def test_remember_tool_refuses_a_credential(mem_ctx, memory):
    result = Remember().run(mem_ctx, {"kind": "fact", "content": "api_key = sk-abcd1234efgh5678"})
    assert not result.ok
    assert memory.stats()["total"] == 0


def test_remember_tool_rejects_a_bad_kind(mem_ctx):
    assert not Remember().run(mem_ctx, {"kind": "hunch", "content": "something"}).ok


def test_recall_tool_finds_what_remember_stored(mem_ctx):
    Remember().run(mem_ctx, {"kind": "fact", "content": "the kumquat service owns billing"})
    result = RecallMemory().run(mem_ctx, {"query": "who owns billing kumquat"})
    assert result.ok and "kumquat" in result.content


def test_recall_tool_is_clear_when_nothing_matches(mem_ctx):
    result = RecallMemory().run(mem_ctx, {"query": "nonexistent subject"})
    assert result.ok and "nothing remembered" in result.content


def test_memory_tools_degrade_gracefully_without_a_store(config, tmp_path):
    ctx = ToolContext(config=config, project_root=tmp_path, agent=_FakeAgent(None))
    assert not Remember().run(ctx, {"kind": "fact", "content": "x"}).ok
    assert not RecallMemory().run(ctx, {"query": "x"}).ok


# -- near-duplicate merging (found by live testing, not by design) ---------


def test_the_same_preference_phrased_twice_is_one_record(memory):
    """The user states it; the model then records its own wording. One preference."""
    a = memory.remember("preference", "From now on always use four-space indentation, never tabs")
    b = memory.remember("preference", "Always use four-space indentation and never use tabs")
    assert a.id == b.id
    assert memory.stats()["preference"] == 1


def test_genuinely_different_preferences_stay_separate(memory):
    memory.remember("preference", "Never commit directly to the main branch")
    memory.remember("preference", "Always write docstrings for public functions")
    memory.remember("preference", "Use four-space indentation everywhere")
    assert memory.stats()["preference"] == 3


def test_merging_keeps_the_fuller_phrasing(memory):
    memory.remember("preference", "always run the linter")
    memory.remember("preference", "always run the linter before you commit anything")
    stored = memory.all(kind="preference")[0]
    assert "before you commit" in stored.content
