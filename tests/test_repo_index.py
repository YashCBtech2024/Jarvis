"""Repository intelligence: indexing, parsing, search, dependencies, increments.

Everything runs against a sample repository generated fresh in tmp_path, with
its index in tmp_path too - nothing touches the real project or JARVIS_HOME.
"""

from __future__ import annotations

import os
import sqlite3
import textwrap
import time
from pathlib import Path

import pytest

from jarvis.repo import RepoIndex, RepoQuery, close_all
from jarvis.repo import parsing, report as rep
from jarvis.repo.scanner import IgnoreRules, redact, scan

FILES = {
    "shop/__init__.py": '"""A tiny shop."""\nfrom .models import User\n__version__ = "1.0"\n',
    "shop/models.py": '''
        """Domain objects."""
        from dataclasses import dataclass


        @dataclass
        class User:
            """A registered customer."""
            name: str
            password_hash: str

            def check_password(self, hashed: str) -> bool:
                return self.password_hash == hashed


        class Product:
            def __init__(self, sku: str, price: float):
                self.sku = sku
                self.price = price
        ''',
    "shop/storage.py": '''
        """Loading and saving users as JSON."""
        import json
        from pathlib import Path

        from .models import User

        DB_PATH = "data/users.json"


        def load_users(path: str = DB_PATH) -> dict:
            """Read every user from disk."""
            raw = json.loads(Path(path).read_text())
            return {k: User(**v) for k, v in raw.items()}


        def save_users(path: str, users: dict) -> None:
            Path(path).write_text(json.dumps({k: vars(u) for k, u in users.items()}))
        ''',
    "shop/auth.py": '''
        """Authentication: checking a user's password and opening a session."""
        import hashlib

        from .models import User
        from .storage import load_users


        def hash_password(password: str) -> str:
            return hashlib.sha256(password.encode()).hexdigest()


        def authenticate(username: str, password: str) -> User | None:
            """Return the user if the password matches, else None."""
            users = load_users()
            user = users.get(username)
            if user and user.check_password(hash_password(password)):
                return user
            return None


        class Session:
            def __init__(self, user: User):
                self.user = user

            def refresh(self):
                return self.validate()

            def validate(self):
                return self.user is not None
        ''',
    "shop/pricing.py": '''
        """Discounts and tax."""
        TAX_RATE = 0.2


        def apply_discount(amount: float, code: str = "") -> float:
            if code == "HALF":
                return amount / 2
            return amount
        ''',
    "shop/cart.py": '''
        from . import pricing
        from .models import Product


        class Cart:
            """Items a customer intends to buy."""

            def __init__(self):
                self.items: list[Product] = []

            def add(self, product: Product) -> None:
                self.items.append(product)

            def subtotal(self) -> float:
                return sum(p.price for p in self.items)

            def total(self, code: str = "") -> float:
                return pricing.apply_discount(self.subtotal(), code) * (1 + pricing.TAX_RATE)
        ''',
    "shop/api.py": '''
        """HTTP-style handlers."""
        from shop.auth import authenticate as do_auth
        from shop.cart import Cart
        from shop.models import Product


        def login_handler(request: dict) -> dict:
            user = do_auth(request["username"], request["password"])
            return {"ok": user is not None}


        def checkout(request: dict) -> float:
            cart = Cart()
            for sku, price in request["items"]:
                cart.add(Product(sku, price))
            return cart.total(request.get("code", ""))
        ''',
    "main.py": '''
        from shop.api import login_handler


        def main():
            print(login_handler({"username": "a", "password": "b"}))


        if __name__ == "__main__":
            main()
        ''',
    "tests/test_auth.py": '''
        from shop.auth import authenticate, hash_password


        def test_hash_is_stable():
            assert hash_password("x") == hash_password("x")


        def test_unknown_user(monkeypatch):
            import shop.auth as a
            monkeypatch.setattr(a, "load_users", lambda: {})
            assert authenticate("nobody", "pw") is None
        ''',
    "README.md": "# Shop\n\nA sample shop.\n\n## Running\n\n`python main.py`\n",
    "config.json": '{"db": "data/users.json", "admin_password": "hunter2-secret", "port": 8080}\n',
    ".env": "API_KEY=sk-abcdefghijklmnopqrstuvwxyz123456\n",
    ".gitignore": "build/\n*.log\ngenerated/\n!generated/keep.py\n",
    "build/gen.py": "def generated():\n    pass\n",
    "generated/skip.py": "X = 1\n",
    "generated/keep.py": "KEEP = 1\n",
    "debug.log": "noise\n",
    "venv/pyvenv.cfg": "home = /usr\n",
    "venv/lib/site.py": "def site_thing():\n    pass\n",
    "weights/model.gguf": "GGUF",
}

INDEXED = sorted([
    "shop/__init__.py", "shop/models.py", "shop/storage.py", "shop/auth.py",
    "shop/pricing.py", "shop/cart.py", "shop/api.py", "main.py", "tests/test_auth.py",
    "README.md", "config.json",
])


def make_repo(root: Path) -> Path:
    for rel, body in FILES.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(textwrap.dedent(body).lstrip("\n"), encoding="utf-8")
    return root


@pytest.fixture
def repo(tmp_path):
    return make_repo(tmp_path / "sample")


@pytest.fixture
def index(repo, tmp_path):
    idx = RepoIndex(repo, tmp_path / "index" / "sample.db")
    idx.update()
    yield idx
    idx.close()


@pytest.fixture
def q(index):
    return RepoQuery(index)


@pytest.fixture(autouse=True)
def _close_cached():
    yield
    close_all()


def bump(path: Path, text: str) -> None:
    """Rewrite with a different mtime, even on filesystems with coarse clocks."""
    before = path.stat().st_mtime_ns if path.exists() else 0
    path.write_text(text, encoding="utf-8")
    if path.stat().st_mtime_ns == before:
        os.utime(path, ns=(before + 10_000_000, before + 10_000_000))


# -- 1. indexing and exclusions ------------------------------------------------

def test_index_contains_exactly_the_project_files(index):
    paths = sorted(r[0] for r in index.db.execute("SELECT path FROM files"))
    # .gitignore negation: generated/ is ignored, so keep.py stays out with it
    # (git cannot re-include a file inside an excluded directory either).
    assert paths == INDEXED


def test_gitignore_negation_and_anchoring():
    rules = IgnoreRules()
    tmp = Path(__file__).parent / "_unused"
    rules.rules.clear()
    from jarvis.repo.scanner import _Rule, _translate
    import re
    for pattern, negate in (("*.log", False), ("!keep.log", True), ("/top.txt", False)):
        body = pattern.lstrip("!")
        anchored = body.startswith("/")
        rx = re.compile(("^" if anchored else "^(?:.*/)?") + _translate(body.lstrip("/")) + "(?:/.*)?$")
        rules.rules.append(_Rule("", rx, negate, False))
    assert rules.ignored("a/b/debug.log", False)
    assert not rules.ignored("a/keep.log", False)
    assert rules.ignored("top.txt", False)
    assert not rules.ignored("sub/top.txt", False)


def test_languages_and_parse_precision_are_recorded(index):
    rows = dict(index.db.execute("SELECT path, precision FROM files").fetchall())
    assert rows["shop/auth.py"] == "ast"
    assert rows["README.md"] == "text"


def test_secrets_are_not_indexed_or_shown(index, q):
    text = " ".join(r[0] for r in index.db.execute("SELECT text FROM search"))
    assert "hunter2" not in text
    assert "sk-abcdef" not in text
    assert "admin_password" in text                      # the key is still findable
    assert "hunter2" not in q.snippet("config.json", 1, 1)
    assert redact('token = request.headers["X"]') == 'token = request.headers["X"]'
    assert "[redacted]" in redact('API_KEY = "abc123secretvalue"')


# -- 2. parsing ---------------------------------------------------------------

def test_python_parsing_extracts_definitions_signatures_and_docs(index):
    rows = {r["qualname"]: dict(r) for r in index.db.execute(
        "SELECT * FROM symbols WHERE path='shop/auth.py'")}
    assert rows["authenticate"]["kind"] == "function"
    assert rows["authenticate"]["signature"] == (
        "def authenticate(username: str, password: str) -> User | None")
    assert rows["authenticate"]["doc"].startswith("Return the user")
    assert rows["Session"]["kind"] == "class"
    assert rows["Session.refresh"]["kind"] == "method"
    model_rows = {r[0]: r[1] for r in index.db.execute(
        "SELECT qualname, kind FROM symbols WHERE path='shop/models.py'")}
    assert model_rows["User.name"] == "attribute"
    assert "dataclass" in index.db.execute(
        "SELECT decorators FROM symbols WHERE qualname='User'").fetchone()[0]


def test_relative_imports_resolve_to_absolute_modules():
    facts = parsing.parse("from . import pricing\nfrom ..core import x\n", "pkg/sub/mod.py", "python")
    assert [(i.module, i.name) for i in facts.imports] == [("pkg.sub", "pricing"), ("pkg.core", "x")]


def test_a_syntax_error_falls_back_to_labelled_regex():
    facts = parsing.parse("def ok(a):\n    pass\ndef broken(:\n", "x.py", "python")
    assert facts.precision == "regex"
    assert "SyntaxError" in facts.error
    assert [s.name for s in facts.symbols] == ["ok", "broken"]


def test_entry_points_are_found(q):
    kinds = {(e["path"], e["kind"]) for e in q.entry_points()}
    assert ("main.py", "main-guard") in kinds
    assert ("main.py", "main-function") in kinds


# -- 3. finding a function -----------------------------------------------------------

def test_find_a_requested_function(q):
    found = q.find_symbol("authenticate")
    assert [(d["path"], d["line"]) for d in found] == [("shop/auth.py", 12)]
    assert q.find_symbol("Cart.total")[0]["path"] == "shop/cart.py"
    assert q.find_symbol("shop.pricing.apply_discount")[0]["path"] == "shop/pricing.py"


# -- 4. dependencies -----------------------------------------------------------------

def test_dependencies_are_resolved_and_labelled(q):
    deps = {(d["raw"], d["target_path"], d["target_symbol"], d["status"])
            for d in q.dependencies("shop/auth.py")}
    assert ("from .models import User", "shop/models.py", "User", "internal-verified") in deps
    assert ("from .storage import load_users", "shop/storage.py", "load_users",
            "internal-verified") in deps
    assert ("import hashlib", None, "", "external") in deps


def test_a_reexport_is_followed_to_its_definition(index, repo):
    bump(repo / "extra.py", "from shop import User\n")
    index.update()
    row = index.db.execute("SELECT target_path, target_symbol, status FROM imports "
                           "WHERE path='extra.py'").fetchone()
    assert tuple(row) == ("shop/models.py", "User", "internal-verified")


# -- 5. callers ---------------------------------------------------------------------

def test_callers_through_an_alias_and_across_files(q):
    callers = {(c["path"], c["caller"], c["confidence"]) for c in q.callers("authenticate")}
    assert ("shop/api.py", "login_handler", "static") in callers       # via `as do_auth`
    assert ("tests/test_auth.py", "test_unknown_user", "static") in callers


def test_module_attribute_and_self_calls_are_static(q):
    discount = {(c["path"], c["caller"], c["confidence"]) for c in q.callers("apply_discount")}
    assert ("shop/cart.py", "Cart.total", "static") in discount          # pricing.apply_discount
    sub = {(c["caller"], c["confidence"]) for c in q.callers("Cart.subtotal")}
    assert ("Cart.total", "static") in sub                                # self.subtotal
    refresh = {(c["caller"], c["confidence"]) for c in q.callers("Session.validate")}
    assert ("Session.refresh", "static") in refresh


def test_unknown_receivers_are_inferred_not_static(q):
    # `user.check_password(...)`: the type of `user` is not known statically.
    rows = q.callers("check_password")
    assert rows and all(r["confidence"] == "inferred" for r in rows)


def test_a_trace_follows_the_execution_path(q):
    edges = q.trace("main.py", "main", depth=4)
    targets = [e["to"] for e in edges]
    assert "shop/api.py:login_handler" in targets
    assert "shop/auth.py:authenticate" in targets
    assert "shop/storage.py:load_users" in targets


# -- 6. module relationships ---------------------------------------------------------

def test_dependents_and_impact(q):
    assert {d["path"] for d in q.dependents("shop/models.py")} >= {
        "shop/auth.py", "shop/storage.py", "shop/cart.py", "shop/api.py", "shop/__init__.py"}
    impact = q.impact(["shop/storage.py"], depth=2)
    assert impact["shop/auth.py"] == 1
    assert impact["shop/api.py"] == 2


def test_deps_report_explains_relationships(q):
    text = rep.deps_report(q, "shop.auth")
    assert "shop/auth.py" in text.splitlines()[0]
    assert "-> shop/storage.py:load_users [internal-verified]" in text
    assert "external imports: hashlib" in text
    assert "shop/api.py:" in text                     # imported by
    assert "main.py" in text                          # indirectly affected


# -- 7. search ------------------------------------------------------------------------

def test_search_finds_where_authentication_is_implemented(q):
    hits, base, added = q.search("Where is authentication implemented?")
    assert hits[0].path == "shop/auth.py"
    assert "authentication" in base and "login" in added


def test_search_prefers_code_over_its_tests_unless_asked(q):
    hits, _, _ = q.search("hash password")
    assert not hits[0].path.startswith("tests/")
    hits, _, _ = q.search("tests for hash password")
    assert hits[0].path.startswith("tests/")


def test_search_report_gives_grounded_references(q):
    text = rep.search_report(q, "discount code")
    assert "shop/pricing.py:5" in text
    assert "apply_discount" in text


# -- 8. incremental updates ------------------------------------------------------------

def test_a_noop_update_reads_nothing(index):
    report = index.update()
    assert not report.changed
    assert report.unchanged == len(INDEXED)


def test_a_modified_file_is_detected_and_only_it_is_reparsed(index, repo):
    stamps = dict(index.db.execute("SELECT path, indexed_at FROM files").fetchall())
    status = index.status()
    assert not status["stale"]
    bump(repo / "shop/pricing.py",
         (repo / "shop/pricing.py").read_text() + "\n\ndef free_shipping(total):\n    return total > 50\n")
    status = index.status()
    assert status["stale"] and status["modified"] == ["shop/pricing.py"]

    report = index.update()
    assert report.modified == ["shop/pricing.py"] and not report.added and not report.deleted
    after = dict(index.db.execute("SELECT path, indexed_at FROM files").fetchall())
    assert after["shop/pricing.py"] > stamps["shop/pricing.py"]
    assert all(after[p] == stamps[p] for p in stamps if p != "shop/pricing.py")
    assert RepoQuery(index).find_symbol("free_shipping")[0]["line"] == 11


def test_a_touched_but_identical_file_is_not_reparsed(index, repo):
    p = repo / "shop/models.py"
    st = p.stat()
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 5_000_000_000))
    report = index.update()
    assert report.touched_only == 1 and not report.changed


def test_new_and_deleted_files_update_relationships(index, repo):
    bump(repo / "shop/coupons.py", "from .pricing import apply_discount\n\n"
                                   "def redeem(amount):\n    return apply_discount(amount, 'HALF')\n")
    (repo / "shop/cart.py").unlink()
    report = index.update()
    assert report.added == ["shop/coupons.py"]
    assert report.deleted == ["shop/cart.py"]
    q = RepoQuery(index)
    assert q.find_symbol("Cart") == []
    assert ("shop/coupons.py", "redeem", "static") in {
        (c["path"], c["caller"], c["confidence"]) for c in q.callers("apply_discount")}
    broken = {d["raw"]: d["status"] for d in q.dependencies("shop/api.py")}
    assert broken["from shop.cart import Cart"] == "internal-missing"
    # Only files whose relationships could change were re-resolved.
    assert 0 < report.reresolved < len(INDEXED)


# -- 9. corrupt and stale indexes -------------------------------------------------------

def test_a_corrupted_index_is_set_aside_and_rebuilt(repo, tmp_path):
    db_path = tmp_path / "index" / "bad.db"
    db_path.parent.mkdir(parents=True)
    db_path.write_bytes(b"this is not a database" * 100)
    idx = RepoIndex(repo, db_path)
    assert "unreadable" in idx.repair_note or "integrity" in idx.repair_note
    report = idx.update()
    assert report.rebuilt and len(report.added) == len(INDEXED)
    assert RepoQuery(idx).find_symbol("authenticate")
    assert list(db_path.parent.glob("bad.db.bad-*")), "the bad file is kept aside, not deleted"
    idx.close()


def test_an_index_from_an_older_parser_is_rebuilt(index, repo):
    index.db.execute("UPDATE meta SET value='0' WHERE key='parser'")
    index.db.commit()
    path = index.db_path
    index.close()
    reopened = RepoIndex(repo, path)
    assert "parser version" in reopened.repair_note
    assert reopened.update().rebuilt
    reopened.close()


def test_rebuild_on_request(index):
    report = index.rebuild()
    assert report.rebuilt and len(report.added) == len(INDEXED)


def test_an_index_for_another_root_is_not_reused(index, tmp_path):
    other = make_repo(tmp_path / "other")
    path = index.db_path
    index.close()
    reopened = RepoIndex(other, path)
    assert reopened.repair_note == "index belongs to another root"
    reopened.close()


# -- 10. context for a multi-file task ----------------------------------------------------

def test_context_for_a_multi_file_change(q):
    text = q.context_for("Add a discount code check to checkout so invalid codes are rejected",
                         token_budget=900)
    assert "shop/pricing.py" in text and "shop/api.py" in text
    assert "apply_discount" in text
    assert "Also check, because they import the files above:" in text or "imported by" in text
    assert len(text) <= 900 * 3.6 + 400


def test_context_names_the_files_a_symbol_change_affects(q):
    text = q.context_for("change authenticate() to reject empty passwords", token_budget=900)
    first = text.splitlines()[0]
    assert first.startswith("## shop/auth.py")
    assert "imported by: shop/api.py" in text


# -- tools and agent integration ----------------------------------------------------------

def test_repo_tools_answer_with_references(repo, tmp_path, monkeypatch):
    from jarvis.config import DEFAULTS, Config
    from jarvis.tools.base import ToolContext
    from jarvis.tools.repo_tools import RepoDeps, RepoIndexTool, RepoSearch, RepoSymbol

    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "home"))
    ctx = ToolContext(config=Config(dict(DEFAULTS), repo), project_root=repo)
    sym = RepoSymbol().run(ctx, {"name": "authenticate", "trace": True})
    assert sym.ok and "shop/auth.py:12" in sym.content and "[static]" in sym.content
    assert "shop/storage.py:load_users" in sym.content
    deps = RepoDeps().run(ctx, {"path": "shop/cart.py"})
    assert "imported by" in deps.content and "shop/api.py" in deps.content
    found = RepoSearch().run(ctx, {"query": "where is the password hashed"})
    assert "shop/auth.py" in found.content
    assert "up to date" in RepoIndexTool().run(ctx, {"action": "status"}).content
    bump(repo / "shop/pricing.py", "TAX_RATE = 0.1\n")
    status = RepoIndexTool().run(ctx, {"action": "status"}).content
    assert "modified: shop/pricing.py" in status
    assert (tmp_path / "home" / "repo-index").is_dir()
    assert not (repo / ".jarvis").exists(), "the index must not be written into the project"


def test_the_agent_retrieves_context_before_coding(repo, tmp_path, monkeypatch):
    from jarvis.config import DEFAULTS, Config
    from test_agent_loop import ScriptedProvider, make_agent, text_turn

    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "home"))
    config = Config(dict(DEFAULTS), repo)
    provider = ScriptedProvider([text_turn("Looked at it.")])
    agent = make_agent(config, provider)
    agent.run_turn("Fix authenticate so that an empty password is rejected")
    system = provider.calls[0]["messages"][0]["content"]
    assert "# Repository context (retrieved for this request)" in system
    assert "## shop/auth.py" in system
    assert "def authenticate(username: str, password: str)" in system
    # Selective, not the whole repository.
    assert "shop/pricing.py" not in system.split("# Repository context")[1].split("Also check")[0]


def test_chat_does_not_trigger_retrieval(repo, tmp_path, monkeypatch):
    from jarvis.config import DEFAULTS, Config
    from test_agent_loop import ScriptedProvider, make_agent, text_turn

    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "home"))
    provider = ScriptedProvider([text_turn("Hello!")])
    agent = make_agent(Config(dict(DEFAULTS), repo), provider)
    agent.run_turn("good morning")
    assert "# Repository context" not in provider.calls[0]["messages"][0]["content"]


def test_a_change_that_breaks_an_importer_is_caught(repo, tmp_path, monkeypatch):
    """Renaming load_users breaks shop/auth.py, which did not change."""
    from jarvis.config import DEFAULTS, Config
    from test_agent_loop import ScriptedProvider, make_agent, text_turn, tool_turn

    monkeypatch.setenv("JARVIS_HOME", str(tmp_path / "home"))
    config = Config(dict(DEFAULTS), repo)
    config.set("completion_feedback_rounds", 0)
    config.set("probe_tests", False)
    storage = (repo / "shop/storage.py").read_text()
    provider = ScriptedProvider([
        tool_turn("write_file", {"path": "shop/storage.py",
                                 "content": storage.replace("def load_users", "def read_users")}),
        text_turn("Renamed load_users to read_users."),
        text_turn("Noted."),
    ])
    agent = make_agent(config, provider)
    agent.run_turn("rename load_users to read_users in shop/storage.py")
    failures = [str(p) for p in agent.last_probes.failures]
    assert any("dependent import shop.auth" in f and "shop/storage.py" in f for f in failures), failures


def test_package_modules_are_probed_with_their_package(repo):
    from jarvis.brain import verify
    probes = verify.import_probe(["shop/auth.py", "shop/__init__.py", "main.py"], repo)
    assert [(p.name, p.ok) for p in probes] == [
        ("import shop.auth", True), ("import shop", True), ("import main", True)]


def test_indexing_this_size_of_repo_is_fast(index, repo):
    started = time.time()
    index.update()
    assert time.time() - started < 2.0
