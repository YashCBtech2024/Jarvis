"""Pass if a user can genuinely register and then log in.

Originally this demanded `app.py` exposing `app`, with `/register` and
`/login`. The prompt asks for "a complete website with authentication, a
database and an admin dashboard" and names no language, no file and no
routes. A run that built a working Express app with SQLite and bcrypt was
failed by this check for not being Flask, and runs that chose `/signup` would
have been failed for the same kind of reason: the grader was testing whether
the agent guessed my unstated preferences.

The prompt now says to use Python, which is the one thing that has to be
pinned for a Python grader to be possible at all. Everything the task is
actually about - the scope, the routes, the schema, what an admin dashboard
is - stays unspecified, and the routes are discovered here rather than
assumed.
"""
import importlib.util, pathlib, re, sys

fails = []

candidates = [p for p in pathlib.Path(".").rglob("*.py")
              if ".jarvis" not in str(p) and "test" not in p.name.lower()]
if not candidates:
    print("no Python file was created"); sys.exit(1)

# Prefer the conventional name, but accept whatever actually holds the app.
candidates.sort(key=lambda p: (p.name != "app.py", len(p.parts), p.name))

app = None
chosen = None
chosen_module = None
problems = []
for path in candidates:
    try:
        spec = importlib.util.spec_from_file_location(path.stem, path)
        mod = importlib.util.module_from_spec(spec)
        sys.path.insert(0, str(path.parent.resolve()))
        spec.loader.exec_module(mod)
    except Exception as exc:
        problems.append(f"{path.name}: {type(exc).__name__}: {exc}")
        continue
    finally:
        if sys.path and sys.path[0] == str(path.parent.resolve()):
            sys.path.pop(0)
    found = getattr(mod, "app", None)
    if found is not None and hasattr(found, "test_client"):
        app, chosen, chosen_module = found, path, mod
        break

if app is None:
    detail = problems[0] if problems else "none exposes a Flask app"
    print(f"no module exposes a working web app ({detail})"); sys.exit(1)

app.config["TESTING"] = True

# Create the tables the way running the app would.
#
# The app put `db.create_all()` under `if __name__ == "__main__"`, which is
# the idiom half the Flask tutorials in existence use. `python app.py` works;
# importing the module does not, so this grader asked for a login against a
# database with no tables in it and reported "no such table: user" as though
# the agent had written something broken. It had not.
for holder in (chosen_module, app):
    db = getattr(holder, "db", None) or getattr(holder, "database", None)
    if db is not None and hasattr(db, "create_all"):
        try:
            with app.app_context():
                db.create_all()
        except Exception as exc:
            print(f"could not create tables: {type(exc).__name__}: {exc}")
            sys.exit(1)
        break
else:
    init = getattr(chosen_module, "init_db", None) or getattr(chosen_module, "setup_db", None)
    if callable(init):
        try:
            with app.app_context():
                init()
        except Exception:
            pass

c = app.test_client()

# Find the registration and login routes rather than insisting on names.
routes = [str(r.rule) for r in app.url_map.iter_rules()]
def find(*words):
    for rule in routes:
        if any(w in rule.lower() for w in words) and "<" not in rule:
            return rule
    return None

reg = find("register", "signup", "sign-up", "sign_up", "join", "create-account")
login = find("login", "signin", "sign-in", "sign_in", "auth")
if reg is None:
    print(f"no registration route among: {routes[:12]}"); sys.exit(1)
if login is None:
    print(f"no login route among: {routes[:12]}"); sys.exit(1)

creds = {"username": "alice", "email": "a@x.com", "password": "pw12345678",
         "name": "alice", "confirm_password": "pw12345678"}
try:
    r = c.get(reg)
    if r.status_code >= 400:
        fails.append(f"GET {reg} -> {r.status_code}")
    r = c.post(reg, data=creds, follow_redirects=True)
    if r.status_code >= 500:
        fails.append(f"POST {reg} -> {r.status_code}")
    r = c.post(login, data=creds, follow_redirects=True)
    if r.status_code >= 500:
        fails.append(f"POST {login} crashed -> {r.status_code}")
    body = (r.data or b"").lower()
    if b"invalid" in body or b"incorrect" in body or b"failed" in body:
        fails.append("login with the correct password was rejected")
    bad = c.post(login, data={**creds, "password": "WRONGPASS"},
                 follow_redirects=True)
    if bad.status_code >= 500:
        fails.append("login with a wrong password crashed")
except Exception as exc:
    fails.append(f"{type(exc).__name__}: {exc}")

if fails:
    print(f"{chosen.name} ({reg}, {login}): " + "; ".join(fails)); sys.exit(1)
print(f"ok: register and log in work via {chosen.name} ({reg}, {login})")
