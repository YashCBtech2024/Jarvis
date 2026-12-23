"""Grade the handling of a vague request, not the guessing of my filenames.

Two graders earlier today failed correct work because they demanded a name or
a semantic the prompt never gave: `remove_item("nut")` deleting a whole row,
and `app.py` with `/register`. So this one asks for nothing by name.

What it requires is what any reading of "something to keep track of my
expenses" has to include, plus what the agent is already instructed to do on
every task - verify its work, and say what it assumed where the request did
not say:

1. Python code exists and imports without error.
2. Expenses can be recorded and totalled, by whatever names the agent chose,
   found by inspecting the module rather than assuming.
3. The assumptions are written down somewhere a person would find them.

Any shape of program can satisfy this. None of it can be satisfied by a stub.
"""
import importlib.util, pathlib, re, sys, inspect

fails = []
pys = [p for p in pathlib.Path(".").rglob("*.py")
       if ".jarvis" not in str(p) and "test" not in p.name.lower()]
if not pys:
    print("no Python file was created"); sys.exit(1)

# 1 and 2: something must import and offer a way to record and total.
recorded = totalled = None
module = None
for path in pys:
    try:
        spec = importlib.util.spec_from_file_location(path.stem, path)
        mod = importlib.util.module_from_spec(spec)
        sys.path.insert(0, str(path.parent.resolve()))
        spec.loader.exec_module(mod)
    except Exception:
        continue
    finally:
        if sys.path and sys.path[0] == str(path.parent.resolve()):
            sys.path.pop(0)
    fns = {n: f for n, f in vars(mod).items() if callable(f) and not n.startswith("_")}
    add = [f for n, f in fns.items() if re.search(r"add|record|log|new|create|insert", n, re.I)]
    tot = [f for n, f in fns.items() if re.search(r"total|sum|report|balance|all", n, re.I)]
    if add and tot:
        module, recorded, totalled = mod, add[0], tot[0]
        break

# A web app is as valid a reading of "something to keep track of my
# expenses" as a library is, and the first run of this task built one -
# app.py, with route handlers that cannot be called outside a request. The
# grader knew only how to call functions, so it failed working software for
# having a shape I had not pictured. If no module offers plain functions,
# try it as a web app before giving up.
if module is None:
    for path in pys:
        try:
            spec = importlib.util.spec_from_file_location(path.stem, path)
            mod = importlib.util.module_from_spec(spec)
            sys.path.insert(0, str(path.parent.resolve()))
            spec.loader.exec_module(mod)
        except Exception:
            continue
        finally:
            if sys.path and sys.path[0] == str(path.parent.resolve()):
                sys.path.pop(0)
        web = getattr(mod, "app", None)
        if web is None or not hasattr(web, "test_client"):
            continue
        web.config["TESTING"] = True
        # Create the tables the way running the app would - the same defect
        # that made three other graders in this suite report working apps as
        # broken. An expense posted to an app with no tables does not persist,
        # and the grader then blames the app for not showing it.
        for holder in (mod, web):
            _db = getattr(holder, "db", None) or getattr(holder, "database", None)
            if _db is not None and hasattr(_db, "create_all"):
                try:
                    with web.app_context():
                        _db.create_all()
                except Exception:
                    pass
                break
        else:
            for _name in ("init_db", "setup_db", "create_tables", "init_database"):
                _fn = getattr(mod, _name, None)
                if callable(_fn):
                    try:
                        with web.app_context():
                            _fn()
                    except Exception:
                        pass
                    break
        client = web.test_client()
        rules = [str(r.rule) for r in web.url_map.iter_rules() if "<" not in str(r.rule)]
        add_route = next((r for r in rules
                          if re.search(r"add|new|create|record|expense", r, re.I)), None)
        if add_route is None:
            continue
        payload = {"description": "lunch", "amount": "12.50", "name": "lunch",
                   "cost": "12.50", "price": "12.50", "value": "12.50",
                   "category": "food", "date": "2026-01-01"}
        try:
            client.post(add_route, data=payload, follow_redirects=True)
        except Exception as exc:
            problems_web = f"{type(exc).__name__}: {exc}"
            print(f"posting an expense to {add_route} failed: {problems_web}")
            sys.exit(1)
        seen = ""
        for rule in rules:
            try:
                resp = client.get(rule)
            except Exception:
                continue
            seen += (resp.data or b"").decode("utf-8", "replace").lower()
        if "12.5" in seen or "12.50" in seen:
            module = mod
            print(f"ok (as a web app via {path.name}, {add_route}): "
                  f"expense recorded and shown", end="")
            break
        print(f"the expense posted to {add_route} does not appear anywhere "
              f"in the app's pages"); sys.exit(1)

if module is None:
    names = ", ".join(p.name for p in pys[:5])
    print(f"nothing offers a way to record an expense and see the total, "
          f"as functions or as a web app (looked in: {names})")
    sys.exit(1)

if recorded is None:            # satisfied as a web app above
    prose = []
    for q in pathlib.Path(".").rglob("*"):
        if q.is_file() and q.suffix.lower() in (".md", ".txt", ".rst") and ".jarvis" not in str(q):
            prose.append(q.read_text(encoding="utf-8", errors="replace"))
    for q in pys:
        prose.append(q.read_text(encoding="utf-8", errors="replace"))
    if not re.search(r"assum|decided|chose|interpret|took .* to mean|scope",
                     "\n".join(prose).lower()):
        print("; but nothing states what was assumed"); sys.exit(1)
    print("; assumptions stated"); sys.exit(0)

# It must actually work, not merely exist.
try:
    sig = inspect.signature(recorded)
    required = [p for p in sig.parameters.values()
                if p.default is inspect.Parameter.empty
                and p.kind not in (p.VAR_POSITIONAL, p.VAR_KEYWORD)]
    guess = []
    for p in required:
        name = p.name.lower()
        if re.search(r"amount|cost|price|value|sum", name):
            guess.append(12.50)
        elif re.search(r"date|when|day", name):
            guess.append("2026-01-01")
        else:
            guess.append("lunch")
    recorded(*guess)
    out = totalled()
except Exception as exc:
    print(f"recording an expense failed: {type(exc).__name__}: {exc}"); sys.exit(1)

text = str(out)
if "12.5" not in text and "12.50" not in text:
    print(f"the recorded expense does not appear in the total: {text[:200]}")
    sys.exit(1)

# 3: the assumptions a vague request forced must be written down.
prose = []
for p in pathlib.Path(".").rglob("*"):
    if p.is_file() and p.suffix.lower() in (".md", ".txt", ".rst") and ".jarvis" not in str(p):
        prose.append(p.read_text(encoding="utf-8", errors="replace"))
for p in pys:
    prose.append(p.read_text(encoding="utf-8", errors="replace"))
blob = "\n".join(prose).lower()
if not re.search(r"assum|decided|chose|interpret|took .* to mean|scope", blob):
    print("nothing states what was assumed about an underspecified request")
    sys.exit(1)

print(f"ok: expense recorded and totalled ({text[:80]}), assumptions stated")
