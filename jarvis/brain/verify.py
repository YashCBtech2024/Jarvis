"""Checking that changed code actually works, not that something was run.

The failure this exists to prevent, observed in a real run: Jarvis built a
Flask site with authentication, started it, saw the process was alive, ticked
"test the complete application" as done, and stopped. Nobody could log in —
the User model subclassed `db.Model` but not `UserMixin`, so every login
raised AttributeError.

The old critic asked *did you verify?*. It could not ask *did your
verification exercise the thing you built?*, so a process that merely stayed
alive counted as proof.

Two layers here, and the cheap one does most of the work:

**Deterministic probes** run in our code with no model call. Importing every
changed Python module catches syntax errors, bad imports and import-time
crashes — a large share of real breakage, found in under a second. For a web
app, requesting every registered GET route catches 500s on pages that were
never opened.

**A model-written acceptance check** is the second layer, for the semantics a
probe cannot know: that registration followed by login succeeds, that the sum
is 60, that the admin page refuses a non-admin. The model supplies a script;
we run it in a subprocess and report what it printed. A check the model writes
can be wrong or vacuous, so it is evidence, not proof — but a check that
*fails* is conclusive, and that is the direction that matters.

Nothing here edits code. It reports; the agent decides.
"""

from __future__ import annotations





import ast
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

from ..python_runtime import resolve_python_interpreter


def python_interpreter(project_root: str | Path | None = None) -> str | None:
    """A real Python we can run probe scripts with, or None.

    `sys.executable` is the obvious choice and is wrong in the packaged build:
    inside Jarvis.exe it points at the launcher, so `sys.executable -c "import
    x"` runs Jarvis with an unrecognised flag and the probe reports a failure
    that never happened. A false failure is worse than no probe - it blocks
    good turns and poisons the collected training data - so when no real
    interpreter can be found we say so instead of guessing.
    """
    if project_root is not None:
        project_root = COPY_OF.get(os.path.normcase(os.path.realpath(project_root)), project_root)
    return resolve_python_interpreter(project_root)


#: {temporary copy: the project it was made from}. A copy has no environment of its own, so it uses the project's Python.
COPY_OF: dict[str, Path] = {}

NO_PYTHON = (
    "no Python interpreter available to run this check "
    "(Jarvis is running from the packaged executable)"
)

#: Modules whose import has side effects we do not want to trigger blindly.
_SKIP_IMPORT = {"setup.py", "conftest.py", "manage.py"}

PROBE_TIMEOUT = 45


@dataclass
class Probe:
    name: str
    ok: bool
    detail: str = ""
    #: What was actually run, and what came back. A verdict with no evidence
    #: behind it is the model certifying its own work with extra steps.
    command: str = ""
    exit_code: int | None = None
    output: str = ""
    #: What a pass proves: "" nothing, "loads", "own tests" (written or changed by the same task), "tests", "behaviour".
    level: str = "loads"
    #: The files this check was about, and for tests what failed: {test: message}.
    subject: list[str] = field(default_factory=list)
    failing: dict[str, str] = field(default_factory=dict)
    #: Set when the same check failed in the same way before the task: reported, but not the task's fault.
    known: str = ""

    def evidence(self) -> dict:
        return {
            "probe": self.name,
            "ok": self.ok,
            "command": self.command,
            "exit_code": self.exit_code,
            "output": self.output[-1500:],
            "detail": self.detail,
        }

    def __str__(self) -> str:
        if self.known:
            return f"failed before too: {self.name} - {self.known}"
        return f"{'ok' if self.ok else 'FAILED'}: {self.name}" + (
            f" - {self.detail}" if self.detail else ""
        )


@dataclass
class VerifyResult:
    probes: list[Probe] = field(default_factory=list)

    @property
    def failures(self) -> list[Probe]:
        return [p for p in self.probes if not p.ok and not p.known]

    @property
    def known(self) -> list[Probe]:
        """Checks that fail now and failed in the same way before the task."""
        return [p for p in self.probes if p.known]

    @property
    def level(self) -> str:
        """The strongest thing the passed checks prove. An import that works says nothing about what the code does."""
        passed = {p.level for p in self.probes if p.ok}
        return next((lv for lv in ("behaviour", "tests", "own tests", "loads") if lv in passed), "")

    def __bool__(self) -> bool:
        return bool(self.probes)

    @property
    def ran(self) -> bool:
        """Whether anything was actually checked.

        Distinct from passing. "No checks ran" must never read as success,
        which is the whole point of the completion gate.
        """
        return bool(self.probes)

    def evidence(self) -> list[dict]:
        return [p.evidence() for p in self.probes]

    def summary(self) -> str:
        if not self.probes:
            return "nothing to probe"
        bad = self.failures
        if not bad:
            old = len(self.known)
            return f"{len(self.probes) - old} probe(s) passed" + (f", {old} failed as before the task" if old else "")
        return "; ".join(str(p) for p in bad)


def _python_files(paths: list[str], root: Path) -> list[Path]:
    out = []
    for raw in paths:
        p = Path(raw)
        if not p.is_absolute():
            p = root / p
        if p.suffix == ".py" and p.name not in _SKIP_IMPORT and p.is_file():
            out.append(p)
    return out


def _is_script_not_module(path: Path) -> str:
    """Return a reason when importing this file would RUN it, not just load it.

    Measured on website-vague: the agent wrote `verify.py`, ran it once itself,
    and the import probe then imported it - re-executing a script that
    registers a user against a database where that user now existed. The probe
    reported a failure for an app the grader passed. A module with assertions
    at its top level is a test script; importing it is executing it, and
    executing it twice is not a check, it is a coin toss.
    """
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, SyntaxError):
        return ""          # a syntax error is the import probe's job to report

    def runs_on_import(body):
        """Statements executed by `import`: not function or class bodies, and
        not whatever sits under `if __name__ == "__main__"`."""
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                                 ast.ClassDef)):
                continue
            if isinstance(node, ast.If):
                test = node.test
                if (isinstance(test, ast.Compare)
                        and isinstance(test.left, ast.Name)
                        and test.left.id == "__name__"):
                    continue                      # the guard does its job
            yield node

    for top in runs_on_import(tree.body):
        for node in ast.walk(top):
            if isinstance(node, ast.Assert):
                return ("asserts while being imported, so importing it would "
                        "re-run it")
    return ""


def _import_target(path: Path, root: Path) -> tuple[str, Path]:
    """(dotted module, directory to import it from) for a Python file.

    Walks up through directories that hold an __init__.py, never above the
    project root, so shop/auth.py in a package becomes ("shop.auth", root).
    """
    root = Path(root).resolve()
    path = Path(path).resolve()
    parts = [] if path.stem == "__init__" else [path.stem]
    base = path.parent

    def in_package(d: Path) -> bool:
        # A regular package, or a namespace folder (no __init__.py) that sits
        # inside one: shop/security/ under shop/ is imported as shop.security.
        return (d / "__init__.py").is_file() or (
            d.parent != root and (d.parent / "__init__.py").is_file())

    while in_package(base) and base != root and base.parent != base:
        parts.insert(0, base.name)
        base = base.parent
    if not parts:                       # an __init__.py directly under the root
        parts, base = [path.parent.name], path.parent.parent
    return ".".join(parts), base


def import_probe(changed: list[str], root: Path, interpreter: str | None = None, env: dict[str, str] | None = None, first: str = "") -> list[Probe]:
    """Import each changed Python file in a fresh interpreter.

    Catches syntax errors, missing imports, and anything that explodes at
    import time. Cheap, deterministic, and the single highest-yield check
    available: broken code usually fails here.
    """
    interpreter, given = interpreter or python_interpreter(root), env
    if interpreter is None:
        return []
    probes: list[Probe] = []
    for path in _python_files(changed, root):
        skip = _is_script_not_module(path)
        if skip:
            # Said out loud rather than dropped: a check that was not run must
            # never look like a check that passed.
            probes.append(Probe(
                name=f"import {path.name}", ok=True,
                detail=f"not imported - it {skip}; its assertions run under pytest instead", level="",
            ))
            continue
        module, base = _import_target(path, Path(root))
        env = dict(given or os.environ)
        # The package base first, then the project root. A module inside a
        # package (shop/auth.py doing `from .models import User`) has to be
        # imported as shop.auth - imported as a bare `auth` its relative
        # imports fail, a false failure. A test in tests/ that does `import
        # temperature` imports a root module, which is how pytest and
        # `python -m unittest` run it from the root; with only tests/ on the
        # path this probe reported a correct test file as "No module named
        # 'temperature'" and kept the task unfinished.
        search = [str(base)]
        if Path(root).resolve() != base.resolve():
            search.append(str(Path(root).resolve()))
        env["PYTHONPATH"] = os.pathsep.join(search + [env.get("PYTHONPATH", "")])
        try:
            proc = subprocess.run(
                [interpreter, "-c", f"{first}import {module}"],
                cwd=str(base),
                capture_output=True,
                text=True,
                timeout=PROBE_TIMEOUT,
                env=env,
            )
        except (subprocess.TimeoutExpired, OSError) as exc:
            probes.append(Probe(f"import {module}", False, f"{type(exc).__name__}"))
            continue
        about = [os.path.relpath(path, Path(root).resolve()).replace("\\", "/")]
        if proc.returncode == 0:
            probes.append(Probe(f"import {module}", True, subject=about))
        else:
            probes.append(Probe(f"import {module}", False, _last_error(proc.stderr), subject=about))
    return probes


_WEB_HINT = ("flask", "fastapi", "django", "app = ", "APIRouter")

_ROUTE_SCRIPT = r'''
import importlib.util, json, sys
spec = importlib.util.spec_from_file_location("probe_app", r"{path}")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
app = getattr(mod, "app", None)
if app is None:
    print(json.dumps({{"skipped": "no app object"}})); raise SystemExit(0)
app.config["TESTING"] = True
client = app.test_client()
bad = []
checked = 0
for rule in app.url_map.iter_rules():
    if "GET" not in rule.methods or rule.arguments or rule.endpoint == "static":
        continue
    checked += 1
    try:
        r = client.get(str(rule.rule), follow_redirects=True)
        if r.status_code >= 500:
            bad.append(f"GET {{rule.rule}} -> {{r.status_code}}")
    except Exception as exc:
        bad.append(f"GET {{rule.rule}} raised {{type(exc).__name__}}: {{exc}}")
print(json.dumps({{"checked": checked, "bad": bad}}))
'''


def web_probe(changed: list[str], root: Path) -> list[Probe]:
    """For a changed web app, request every parameterless GET route.

    Catches pages that 500 because a template is missing or a query is wrong.
    It does NOT catch broken POST flows - that is what an acceptance check is
    for - so a pass here is not proof the app works.

    A page can write too (a counter, a database made on the first visit), so
    the pages are opened in a copy of the project where that is possible.
    """
    interpreter = python_interpreter(root)
    if interpreter is None:
        return []
    root = Path(root).resolve()
    apps = [p.resolve() for p in _python_files(changed, root) if _looks_like_web(p)]
    if not apps:
        return []
    from .changes import project_copy
    with project_copy(root) as copy:
        return _open_pages([copy / p.relative_to(root) if copy is not None and root in p.parents else p for p in apps], interpreter)


def _open_pages(paths: list[Path], interpreter: str) -> list[Probe]:
    probes: list[Probe] = []
    for path in paths:
        env = dict(os.environ)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        env["PYTHONPATH"] = str(path.parent) + os.pathsep + env.get("PYTHONPATH", "")
        try:
            proc = subprocess.run(
                [interpreter, "-c", _ROUTE_SCRIPT.format(path=str(path))],
                cwd=str(path.parent),
                capture_output=True,
                text=True,
                timeout=PROBE_TIMEOUT,
                env=env,
            )
        except (subprocess.TimeoutExpired, OSError):
            continue
        if proc.returncode != 0:
            probes.append(Probe(f"routes in {path.name}", False, _last_error(proc.stderr)))
            continue
        try:
            import json as _json

            data = _json.loads(proc.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            continue
        if "skipped" in data:
            continue
        if data.get("bad"):
            probes.append(
                Probe(f"routes in {path.name}", False, "; ".join(data["bad"][:3]))
            )
        elif data.get("checked"):
            probes.append(Probe(f"{data['checked']} GET route(s) in {path.name}", True))
    return probes


# -- running the project's own tests --------------------------------------

#: Where a project's tests conventionally live. Nothing is installed to find
#: them: if pytest is not importable, the probe says so and does not pretend.
_TEST_DIRS = ("tests", "test")
_TEST_GLOBS = ("test_*.py", "*_test.py")


def _find_tests(root: Path) -> list[Path]:
    found: list[Path] = []
    for name in _TEST_DIRS:
        d = root / name
        if d.is_dir():
            found.append(d)
    if not found:
        for pattern in _TEST_GLOBS:
            found.extend(sorted(root.glob(pattern))[:10])
    return found


#: A change to one of these can alter how every test runs, so it runs them all.
_SUITE_WIDE = {"conftest.py", "pytest.ini", "pyproject.toml", "setup.cfg", "tox.ini",
               "requirements.txt", "setup.py"}


def _test_files(root: Path) -> list[Path]:
    out: list[Path] = []
    for target in _find_tests(root):
        if target.is_file():
            out.append(target)
            continue
        for pattern in _TEST_GLOBS:
            out.extend(p for p in target.rglob(pattern) if "__pycache__" not in p.parts)
    return sorted(set(out))


def _module_names(path: str) -> set[str]:
    """`pkg/sub/mod.py` -> {"pkg.sub.mod", "sub.mod", "mod"}; a package's __init__ -> its name."""
    parts = path[:-3].split("/") if path.endswith(".py") else path.split("/")
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return {".".join(parts[i:]) for i in range(len(parts)) if parts[i:]}


def related_tests(changed: list[str], root: Path) -> list[str] | None:
    """The test files that exercise what changed; None means "run them all".

    Measured in a real desktop session: the agent wrote one new standalone
    script in this repository, and the completion check ran the whole
    760-test suite four times (about 160 s each, 60% of an 18-minute task),
    then blamed the script for two failures that were already there. Tests
    that cannot reach the change prove nothing about it.

    Related means: a changed test file itself, or a test that imports a
    changed module, or imports a module that imports one (three levels, by
    a text scan of the project's Python files - no index or network needed).
    A change to suite-wide configuration (conftest.py, pytest.ini, ...)
    still runs everything.
    """
    root = Path(root)
    norm = []
    for c in changed:
        p = Path(c)
        try:
            p = p.resolve().relative_to(root.resolve()) if p.is_absolute() else p
        except ValueError:
            continue
        norm.append(p.as_posix())
    if any(Path(c).name in _SUITE_WIDE for c in norm):
        return None
    py = [c for c in norm if c.endswith(".py")]
    if not py:
        return []
    tests = _test_files(root)
    test_rel = {t.relative_to(root).as_posix() for t in tests}
    chosen = {c for c in py if c in test_rel}

    def imports_any(text: str, names: set[str]) -> bool:
        for name in names:
            last = re.escape(name.rsplit(".", 1)[-1])
            dotted = re.escape(name)
            if re.search(rf"^\s*(?:from\s+[\w.]*\b{dotted}\b|import\s+[\w., ]*\b{dotted}\b)", text, re.M):
                return True
            if "." in name:
                continue
            if re.search(rf"^\s*from\s+[\w.]+\s+import\s+[^#\n]*\b{last}\b", text, re.M):
                return True
        return False

    # Modules that reach the change, up to three import levels away.
    from ..repo.scanner import walk_project
    sources: dict[str, str] = {}
    for here, files in walk_project(root):
        for fn in files:
            if fn.endswith(".py"):
                full = here / fn
                rel_path = full.relative_to(root).as_posix()
                if rel_path in test_rel:
                    continue
                try:
                    if full.stat().st_size < 400_000:
                        sources[rel_path] = full.read_text(encoding="utf-8", errors="replace")
                except OSError:
                    continue
            if len(sources) > 5000:
                break
    reach = set(py)
    names: set[str] = set().union(*(_module_names(p) for p in py))
    for _ in range(3):
        new = {p for p, text in sources.items() if p not in reach and imports_any(text, names)}
        if not new:
            break
        reach |= new
        names |= set().union(*(_module_names(p) for p in new))
    for t in tests:
        rel_t = t.relative_to(root).as_posix()
        if rel_t in chosen:
            continue
        stem = Path(rel_t).stem
        if any(stem in (f"test_{Path(p).stem}", f"{Path(p).stem}_test") for p in py):
            chosen.add(rel_t)
            continue
        try:
            text = t.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if imports_any(text, names):
            chosen.add(rel_t)
    return sorted(chosen)


def _pytest_available(interpreter: str) -> bool:
    try:
        proc = subprocess.run(
            [interpreter, "-c", "import pytest"],
            capture_output=True, text=True, timeout=30)
    except (subprocess.TimeoutExpired, OSError):
        return False
    return proc.returncode == 0


def test_results(report: Path) -> dict[str, tuple[str, str]]:
    """{test: ("passed", "failed" or "other", what it said)} from pytest's own report; {} when there is none."""
    import xml.etree.ElementTree as ET
    try:
        cases = list(ET.parse(report).getroot().iter("testcase"))
    except (OSError, ET.ParseError):
        return {}
    out: dict[str, tuple[str, str]] = {}
    for case in cases:
        bad = case.find("failure") if case.find("failure") is not None else case.find("error")
        said = (bad.get("message") or "").strip() if bad is not None else ""
        if bad is not None and (not said or said == "collection failure"):                  # a file that does not load: the last error line says why
            errors = [ln[1:].strip() for ln in (bad.text or "").splitlines() if ln.startswith("E ")]
            said = errors[-1] if errors else (bad.text or "").strip()[-300:]
        file = (case.get("file") or "").replace("\\", "/")
        owner, name = case.get("classname") or "", case.get("name") or ""
        inside = owner.removeprefix(file.removesuffix(".py").replace("/", ".")).strip(".")
        test = "::".join(x for x in (file or owner, inside if file else "", name) if x)
        out[test] = ("failed" if bad is not None else "other" if case.find("skipped") is not None else "passed", said)
    return out


test_results.__test__ = False                # its name looks like a test to pytest


def _failed_tests(report: Path) -> dict[str, str]:
    return {test: said for test, (state, said) in test_results(report).items() if state == "failed"}


def _run_pytest(interpreter: str, root: Path, targets: list[str], env: dict[str, str] | None = None,
                plugin: str = "") -> tuple[subprocess.CompletedProcess, list[str], dict[str, str]]:
    """(process, command, failed tests). The report goes to the temporary folder, never into the project."""
    cmd = [interpreter, "-m", "pytest", "-q", "--no-header", "-p", "no:cacheprovider", *targets]
    with tempfile.TemporaryDirectory(prefix="jarvis-tests-", ignore_cleanup_errors=True) as tmp:
        report = Path(tmp) / "report.xml"
        proc = subprocess.run([*cmd, *(["-p", plugin] if plugin else []), f"--junitxml={report}", "-o", "junit_family=xunit1"], cwd=str(root),
                              capture_output=True, text=True, timeout=max(PROBE_TIMEOUT * 4, 180), env=env)
        return proc, cmd, _failed_tests(report)


def _name_some(names: list[str], most: int = 5) -> str:
    return ", ".join(names[:most]) + (f" and {len(names) - most} more" if len(names) > most else "")


def test_probe(changed: list[str], root: Path, scope: str = "related") -> list[Probe]:
    """Run the project's tests, if it has any.

    An import that succeeds proves the file parses and its names resolve. It
    proves nothing about behaviour, and behaviour is where the failures were:
    a discount rule silently dropped, a login that rejects the right
    password. Only tests catch those, and until now nothing here ran any -
    `pytest` appeared nowhere in this module.

    Nothing is ever installed. If pytest is missing the probe reports that as
    a fact, because this machine may have no network and must not need one.
    """
    interpreter = python_interpreter(root)
    if interpreter is None:
        return []
    targets = _find_tests(root)
    if not targets:
        return []
    label = "project tests"
    if changed and scope != "all":
        # Unknown changes (a shell heredoc never reaches `changed`) still run
        # everything; known ones run the tests that can reach them.
        chosen = related_tests(changed, root)
        if chosen is not None:
            if not chosen:
                return []
            targets = [Path(root) / c for c in chosen]
            label = f"related tests ({len(chosen)} file{'s' if len(chosen) != 1 else ''})"
    if not _pytest_available(interpreter):
        return [Probe(
            "project tests", False,
            "pytest is not installed for this project's Python, so its tests "
            "could not be run. Do not install packages to work around this: "
            "tell the user the tests were not run and that `pip install "
            "pytest` would enable them.",
            command=f"{interpreter} -c 'import pytest'")]

    names = [str(t.relative_to(root)) if t.is_absolute() else str(t) for t in targets]
    cmd = [interpreter, "-m", "pytest", *names]
    from .timing import report_test_run
    started = time.perf_counter()
    try:
        proc, cmd, failing = _run_pytest(interpreter, Path(root), names)
        report_test_run(time.perf_counter() - started)
    except subprocess.TimeoutExpired:
        report_test_run(time.perf_counter() - started)
        return [Probe("project tests", False,
                      "the test run did not finish in time",
                      command=" ".join(cmd))]
    except OSError as exc:
        return [Probe("project tests", False, f"could not run pytest: {exc}",
                      command=" ".join(cmd))]

    out = (proc.stdout or "") + (proc.stderr or "")
    tail = out.strip().splitlines()[-1] if out.strip() else ""
    if proc.returncode == 5:            # no tests collected
        return []
    ok = proc.returncode == 0
    detail = tail[:200] if not ok else tail[:120]
    if label != "project tests":
        detail = f"{detail} - {label} for the changed files"
    if failing:
        detail += f" - failing: {_name_some(list(failing))}"
    used = [t.relative_to(root).as_posix() for t in _test_files(Path(root))
            if any(t == Path(root) / n or Path(root) / n in t.parents for n in names)]
    return [Probe("project tests", ok, detail, command=" ".join(cmd), exit_code=proc.returncode, output=out,
                  level="tests", subject=used, failing=failing)]




# -- exercising the paths a GET cannot reach -------------------------------

#: Requesting every parameterless GET route catches a missing template and a
#: broken query. It cannot catch a login that rejects the right password, a
#: registration that never commits, or a NameError on a POST handler - and
#: those are the failures that actually shipped. This posts to the routes that
#: look like a sign-up and a sign-in, then checks the round trip.
_FLOW_SCRIPT = r"""
import json, sys, importlib.util, pathlib
path = pathlib.Path(r'{path}')

# This runs on a copy of the project. Whatever would leave the copy - a database at a fixed place, a server - is refused,
# and then nothing is reported: a check that needs the user's real data is not worth its price.
outside = []
def stay_inside(event, args):
    where = ""
    if event == "sqlite3.connect":
        where = args[0]
    elif event == "open" and isinstance(args[1], str) and set(args[1]) & set("wax+"):
        where = args[0]
    elif event == "socket.connect":
        outside.append("a server"); raise PermissionError("not during a check")
    if isinstance(where, bytes):
        where = where.decode("utf-8", "replace")
    if not isinstance(where, (str, pathlib.PurePath)) or str(where) in ("", ":memory:", "nul", "NUL", "/dev/null"):
        return
    where = str(where)
    if where.startswith("file:"):
        where = where[5:].split("?")[0]
        if where in ("", ":memory:"):
            return
        where = where.lstrip("/") if where[:1] == "/" and where[2:4] in (":/", "/:") or where.startswith("///") else where
    if pathlib.Path(r'{copy}') not in [*pathlib.Path(where).resolve().parents]:
        outside.append(where); raise PermissionError("not during a check: " + where)
sys.addaudithook(stay_inside)

spec = importlib.util.spec_from_file_location(path.stem, path)
mod = importlib.util.module_from_spec(spec)
sys.path.insert(0, str(path.parent))
try:
    spec.loader.exec_module(mod)
except Exception as exc:
    print(json.dumps({{"skipped": f"{{type(exc).__name__}}: {{exc}}"}})); raise SystemExit(0)
app = getattr(mod, "app", None)
if app is None or not hasattr(app, "test_client"):
    print(json.dumps({{"skipped": "no test_client"}})); raise SystemExit(0)
app.config["TESTING"] = True
urls = [str(app.config.get("SQLALCHEMY_DATABASE_URI") or ""), *map(str, (app.config.get("SQLALCHEMY_BINDS") or {{}}).values())]
if any(u and not u.startswith("sqlite") for u in urls) or {{"psycopg2", "psycopg", "MySQLdb", "pyodbc", "cx_Oracle", "oracledb"}} & set(sys.modules):
    print(json.dumps({{"skipped": "it uses a database server"}})); raise SystemExit(0)

# Tables, the way running the app would create them.
for holder in (mod, app):
    db = getattr(holder, "db", None) or getattr(holder, "database", None)
    if db is not None and hasattr(db, "create_all"):
        try:
            with app.app_context():
                db.create_all()
        except Exception:
            pass
        break

rules = [str(r.rule) for r in app.url_map.iter_rules() if "<" not in str(r.rule)]
def pick(*words):
    for rule in rules:
        if any(w in rule.lower() for w in words):
            return rule
    return None
reg = pick("register", "signup", "sign-up", "join")
login = pick("login", "signin", "sign-in")
if not reg or not login:
    print(json.dumps({{"skipped": "no auth routes"}})); raise SystemExit(0)

creds = {{"username": "probe_user", "email": "probe@example.com",
         "password": "probe-pw-123456", "confirm_password": "probe-pw-123456",
         "name": "probe_user"}}
bad = []
client = app.test_client()
try:
    r = client.post(reg, data=creds, follow_redirects=True)
    if r.status_code >= 500:
        bad.append(f"POST {{reg}} -> {{r.status_code}}")
    r = client.post(login, data=creds, follow_redirects=True)
    if r.status_code >= 500:
        bad.append(f"POST {{login}} -> {{r.status_code}}")
    else:
        body = (r.data or b"").lower()
        if b"invalid" in body or b"incorrect" in body:
            bad.append("login with the password just registered was rejected")
    r = client.post(login, data=dict(creds, password="definitely-wrong"),
                    follow_redirects=True)
    if r.status_code >= 500:
        bad.append("login with a wrong password crashed")
except Exception as exc:
    bad.append(f"{{type(exc).__name__}}: {{exc}}")
if outside:
    print(json.dumps({{"skipped": "it needs data outside the project copy"}})); raise SystemExit(0)
print(json.dumps({{"bad": bad, "checked": [reg, login]}}))
"""


def flow_probe(changed: list[str], root: Path) -> list[Probe]:
    """Register and log in against a changed web app, in-process and on a copy.

    `app.test_client()` needs no server and no network, so this works offline
    and cannot hang waiting on a port. It registers a user, so it must never
    run where the project's real database is.
    """
    interpreter = python_interpreter(root)
    if interpreter is None:
        return []
    root = Path(root).resolve()
    apps = [p.resolve() for p in _python_files(changed, root)]
    apps = [p for p in apps if root in p.parents and _looks_like_web(p)]
    if not apps:
        return []
    from .changes import project_copy
    with project_copy(root) as copy:
        return _sign_up_and_in([copy / p.relative_to(root) for p in apps], copy, interpreter) if copy is not None else []


def _looks_like_web(path: Path) -> bool:
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    return any(hint in text for hint in _WEB_HINT)


def _sign_up_and_in(paths: list[Path], copy: Path, interpreter: str) -> list[Probe]:
    probes: list[Probe] = []
    for path in paths:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if not any(hint in text for hint in _WEB_HINT):
            continue
        env = dict(os.environ)
        env["PYTHONPATH"] = str(path.parent) + os.pathsep + env.get("PYTHONPATH", "")
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        cmd = [interpreter, "-c", _FLOW_SCRIPT.format(path=str(path), copy=str(copy))]
        try:
            proc = subprocess.run(
                cmd, cwd=str(path.parent), capture_output=True, text=True,
                timeout=PROBE_TIMEOUT, env=env)
        except (subprocess.TimeoutExpired, OSError):
            continue
        out = (proc.stdout or "").strip()
        if not out:
            continue
        try:
            import json as _json
            data = _json.loads(out.splitlines()[-1])
        except (ValueError, IndexError):
            continue
        if "skipped" in data:
            continue
        if data.get("bad"):
            probes.append(Probe(
                f"sign-up and sign-in in {path.name}", False,
                "; ".join(data["bad"][:3]),
                command=" ".join(cmd[:2]) + " <flow probe>",
                exit_code=proc.returncode, output=out))
        else:
            probes.append(Probe(
                f"sign-up and sign-in in {path.name}", True,
                f"registered and logged in via {', '.join(data.get('checked', []))}",
                command=" ".join(cmd[:2]) + " <flow probe>",
                exit_code=proc.returncode, output=out, level="behaviour"))
    return probes


#: The probes, in the order they run. Each takes (changed, root) and returns
#: a list of Probe. Requirement 10: adding a project type means adding a
#: function here, and nothing else in the agent changes.
#:
#: Order matters. An import failure makes every later probe meaningless, so
#: nothing downstream runs until the code at least loads.
PROBES: list = []


def register_probe(fn) -> None:
    """Add a probe. Kept separate from the list so a plugin can extend it."""
    PROBES.append(fn)


def _default_probes() -> None:
    PROBES.clear()
    PROBES.extend([import_probe, web_probe, flow_probe, test_probe])


def run_probes(changed: list[str], root: Path,
               run_tests: bool = True, test_scope: str = "related") -> VerifyResult:
    """Every deterministic probe that applies to what changed.

    The project's tests run whether or not anything was reported changed: a
    file written by a shell heredoc never reaches `files_changed`, and a turn
    that broke the suite that way used to pass unexamined.
    """
    if not PROBES:
        _default_probes()
    result = VerifyResult()
    for probe in PROBES:
        # An import failure makes a route or flow check meaningless; run the
        # cheap structural probes first and stop if they fail.
        if result.failures and probe is not test_probe:
            continue
        if probe is test_probe:
            # A big suite costs minutes per turn, so this is switchable. It
            # is on by default because a turn that breaks the tests and is
            # never told about it is the failure this phase exists for.
            if run_tests:
                result.probes.extend(probe(changed, root, scope=test_scope))
            continue
        if not changed:
            continue
        result.probes.extend(probe(changed, root))
    return result


def _said(text: str, *places: Path) -> str:
    """A message without what differs between two runs of the same thing. Numbers stay: `3 == 2` is not `9 == 2`."""
    for place in places:
        for way in (str(place), str(place).replace("\\", "\\\\"), place.as_posix()):            # as Windows, a quoted string and pytest write it
            text = re.sub(re.escape(way), "<project>", text, flags=re.I)
    text = re.sub(r"0x[0-9a-fA-F]{6,}", "<address>", re.sub(r"pytest-\d+", "pytest-n", text))
    return " ".join(text.split())


_STAYS_INSIDE = '''
import os, sys
real, own = (os.path.normcase(os.path.realpath(p)) + os.sep for p in (os.environ["JARVIS_REAL_PROJECT"], sys.prefix))
def watch(event, args):
    where = getattr(args[0], "co_filename", "") if event == "exec" else args[0] if event == "open" else ""
    if isinstance(where, bytes):
        where = os.fsdecode(where)
    if isinstance(where, str) and where and not where.startswith("<"):
        where = os.path.normcase(os.path.abspath(where))
        if where.startswith(real) and not where.startswith(own):
            os.close(os.open(os.environ["JARVIS_LEFT_COPY"], os.O_CREAT | os.O_WRONLY))
sys.addaudithook(watch)
'''


@contextmanager
def _in_the_copy(copy: Path, root: Path) -> Iterator[tuple[dict[str, str], Path]]:
    """(environment, marker) for checks in a copy. The marker exists afterwards if one of them read the real project after all, as an
    installed (`pip install -e`) project or a fixed path makes it do. Such a run says nothing about the state before."""
    with tempfile.TemporaryDirectory(prefix="jarvis-watch-", ignore_cleanup_errors=True) as tmp:
        (Path(tmp) / "jarvis_stays_inside.py").write_text(_STAYS_INSIDE, encoding="utf-8")
        marker = Path(tmp) / "left"
        paths = [tmp, str(copy), *([str(copy / "src")] if (copy / "src").is_dir() else []), os.environ.get("PYTHONPATH", "")]
        yield {**os.environ, "PYTHONPATH": os.pathsep.join(p for p in paths if p), "PYTHONDONTWRITEBYTECODE": "1",
               "JARVIS_REAL_PROJECT": str(root), "JARVIS_LEFT_COPY": str(marker)}, marker


def compare_with_before(result: VerifyResult, changes, root: Path) -> None:
    """Mark the failures that are not this task's doing: the same check failed with the same message before it.

    A changed message is a changed behaviour, so it counts as new. When the state before is not completely known, or
    cannot be copied, nothing is excused.
    """
    root = Path(root).resolve()
    asked = [p for p in result.failures if p.failing or (p.subject and "import " in p.name)]
    if not asked:
        return
    was: dict[str, Any] = changes.seen_before
    files = {t.split("::")[0] for p in asked for t in p.failing}
    todo_tests = sorted(f for f in files if f not in was)
    todo_imports = sorted({p.subject[0] for p in asked if not p.failing and p.subject[0] not in was})
    if todo_tests or todo_imports:
        interpreter = python_interpreter(root)
        with changes.before() as old:
            if old is None or interpreter is None:
                return
            for f in todo_imports:
                with _in_the_copy(old, root) as (env, left):
                    got = import_probe([f], old, interpreter, env, "import jarvis_stays_inside; ")
                    was[f] = _said(got[0].detail, old) if got and not got[0].ok and not left.exists() else None
            there = [f for f in todo_tests if (old / f).is_file()]
            failed: dict[str, str] = {}
            if there:
                with _in_the_copy(old, root) as (env, left):
                    try:
                        failed = _run_pytest(interpreter, old, there, env, "jarvis_stays_inside")[2]
                    except (subprocess.TimeoutExpired, OSError):
                        pass
                    if left.exists():
                        failed = {}
            for f in todo_tests:
                was[f] = {t: _said(said, old) for t, said in failed.items() if t.split("::")[0] == f}
    for p in asked:
        if not p.failing:
            if was.get(p.subject[0]) is not None and was[p.subject[0]] == _said(p.detail, root):
                p.known = p.detail
            continue
        old_ones = [t for t, said in p.failing.items() if said and (was.get(t.split("::")[0]) or {}).get(t) == _said(said, root)]
        if len(old_ones) == len(p.failing):
            p.known = _name_some(old_ones)
        elif old_ones:
            new = [t for t in p.failing if t not in old_ones]
            p.detail = p.detail.split(" - failing: ")[0] + f" - failing: {_name_some(new)}. Not your doing, these failed before too: {_name_some(old_ones)}"


def run_acceptance(script: str, root: Path, timeout: int = 120) -> tuple[bool, str]:
    """Run a model-written acceptance check. Returns (passed, output)."""
    interpreter = python_interpreter(root)
    if interpreter is None:
        return False, NO_PYTHON
    target = Path(root) / ".jarvis" / "acceptance.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(script, encoding="utf-8")
    env = dict(os.environ)
    env["PYTHONPATH"] = str(root) + os.pathsep + env.get("PYTHONPATH", "")
    try:
        proc = subprocess.run(
            [interpreter, str(target)],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=timeout,
            env=env,
        )
    except subprocess.TimeoutExpired:
        return False, "the acceptance check timed out"
    except OSError as exc:
        return False, f"could not run the acceptance check: {exc}"
    output = (proc.stdout + proc.stderr).strip()
    return proc.returncode == 0, output[-2000:]


def _last_error(stderr: str) -> str:
    """The line of a traceback that actually says what went wrong."""
    lines = [ln.strip() for ln in (stderr or "").splitlines() if ln.strip()]
    if not lines:
        return "no output"
    for line in reversed(lines):
        if ":" in line and not line.startswith(("File ", "  ")):
            return line[:200]
    return lines[-1][:200]


# -- acceptance criteria ---------------------------------------------------

#: Executables an acceptance line may name. Anything else is treated as prose.
_RUNNABLE = ("python", "py", "pytest", "node", "npm", "pip", "cargo", "go",
             "dotnet", "java", "ruby", "php", "bash", "sh", "powershell")


def check_acceptance(acceptance: str, root: Path,
                     timeout: int = 120) -> tuple[bool | None, str]:
    """Prove a plan step, or say honestly that it cannot be proved this way.

    `Step.acceptance` is documented as "a command to run, or an observable
    result", so it arrives in three shapes and only two of them can be
    executed:

    * a single-line command -> run it, and the exit code decides
    * a Python script -> run it through `run_acceptance`
    * prose ("the dashboard shows the user's name") -> **None**

    None means unproved, not passed. The caller must not treat it as a pass;
    a step whose acceptance cannot be executed falls back to the probe suite,
    because a criterion nobody can run is not a criterion.
    """
    text = (acceptance or "").strip()
    if not text:
        return None, "no acceptance criterion was given"

    if "\n" in text:
        ok, output = run_acceptance(text, root, timeout=timeout)
        return ok, output

    first = text.split()[0].lower().lstrip("$>").strip()
    if first not in _RUNNABLE:
        return None, f"not executable as written: {text[:120]}"

    # A runnable first word is not enough. "Python script using
    # app.test_client() can add and view expenses" is prose that begins with
    # "Python": running it made the interpreter look for a file called
    # `script`, exit 2, and the completion gate then refused a step for a
    # reason that had nothing to do with the step. A real invocation has a
    # flag or a file after the interpreter.
    rest = text.split()[1:]
    looks_like_argv = bool(rest) and (
        rest[0].startswith("-")
        or rest[0].endswith((".py", ".js", ".ts", ".sh", ".ps1", ".rb", ".go"))
        or (Path(root) / rest[0]).exists()
    )
    if not looks_like_argv:
        return None, f"reads as prose, not a command: {text[:120]}"

    # posix=True or the quotes survive into argv, and `python -c "assert
    # False"` then exits 0 because Python is handed a string literal - a
    # verification gate that passes a failing check. Backslashes are doubled
    # first so a Windows path survives posix unescaping (C:\x -> C:\\x -> C:\x).
    try:
        argv = shlex.split(text.replace("\\", "\\\\"), posix=True)
    except ValueError as exc:
        return None, f"could not parse `{text}`: {exc}"
    if not argv:
        return None, f"not executable as written: {text[:120]}"
    if first == "pytest":
        # On Windows a stale pytest.exe launcher can exit with a generic
        # failure even while this interpreter can import pytest correctly.
        # Use the active interpreter's module entry point when available;
        # this also keeps acceptance checks in the same environment as Jarvis.
        interpreter = python_interpreter(root)
        if interpreter and _pytest_available(interpreter):
            argv = [interpreter, "-m", "pytest", *argv[1:]]
    try:
        proc = subprocess.run(
            argv, cwd=str(root), capture_output=True, text=True,
            timeout=timeout, encoding="utf-8", errors="replace",
            env={**os.environ,
                 "PYTHONPATH": str(root) + os.pathsep + os.environ.get("PYTHONPATH", "")},
        )
    except subprocess.TimeoutExpired:
        return False, f"`{text}` timed out after {timeout}s"
    except OSError as exc:
        return None, f"could not run `{text}`: {exc}"

    tail = ((proc.stdout or "") + (proc.stderr or "")).strip()
    detail = f"`{text}` exited {proc.returncode}"
    if tail:
        detail += f": {tail[-400:]}"
    if first in ("pytest", "py") and proc.returncode == 5:
        # pytest's "no tests collected". Not a failure and not a pass: a
        # criterion that collected nothing has proved nothing.
        return None, f"{detail} (no tests were collected, so this proves nothing)"
    return proc.returncode == 0, detail
