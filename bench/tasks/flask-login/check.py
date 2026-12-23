"""Pass only if a user can genuinely register and then log in.

This is the check that the first website run would have failed: the app
imported, started and served pages, but login raised AttributeError.
"""
import importlib.util, pathlib, sys
fails = []
if not pathlib.Path("app.py").is_file():
    print("app.py was not created"); sys.exit(1)
spec = importlib.util.spec_from_file_location("site_app", "app.py")
mod = importlib.util.module_from_spec(spec)
try:
    spec.loader.exec_module(mod)
except Exception as exc:
    print(f"app.py does not import: {type(exc).__name__}: {exc}"); sys.exit(1)

app = getattr(mod, "app", None)
if app is None:
    print("app.py does not expose `app`"); sys.exit(1)
# Create the tables the way running the app would.
#
# `db.create_all()` under `if __name__ == "__main__"` is the idiom half the
# Flask tutorials use. `python app.py` works; importing the module does not.
# This grader imports, so it was asking for a login against a database with
# no tables and reporting "no such table" as though the app were broken. It
# also meant the score depended on which idiom the agent happened to pick,
# which is most of why this task's step count swung between 4 and 39.
def _create_tables(module, flask_app):
    for holder in (module, flask_app):
        db = getattr(holder, "db", None) or getattr(holder, "database", None)
        if db is not None and hasattr(db, "create_all"):
            with flask_app.app_context():
                db.create_all()
            return
    for name in ("init_db", "setup_db", "create_tables", "init_database"):
        fn = getattr(module, name, None)
        if callable(fn):
            try:
                with flask_app.app_context():
                    fn()
            except Exception:
                pass
            return

app.config["TESTING"] = True
try:
    _create_tables(mod, app)
except Exception as exc:
    print(f"could not create tables: {type(exc).__name__}: {exc}")
    sys.exit(1)
c = app.test_client()

try:
    r = c.get("/register")
    if r.status_code != 200: fails.append(f"GET /register -> {r.status_code}")
    r = c.post("/register", data={"username": "alice", "email": "a@x.com", "password": "pw12345678"},
               follow_redirects=True)
    if r.status_code >= 500: fails.append(f"POST /register -> {r.status_code}")
    r = c.post("/login", data={"username": "alice", "email": "a@x.com", "password": "pw12345678"},
               follow_redirects=True)
    if r.status_code >= 500:
        fails.append(f"POST /login crashed -> {r.status_code}")
    body = r.data.lower()
    if b"invalid" in body or b"incorrect" in body or b"failed" in body:
        fails.append("login with the correct password was rejected")
    bad = c.post("/login", data={"username": "alice", "email": "a@x.com", "password": "WRONGPASS"},
                 follow_redirects=True)
    if bad.status_code >= 500: fails.append("login with a wrong password crashed")
except Exception as exc:
    fails.append(f"{type(exc).__name__}: {exc}")

print("\n".join(fails) if fails else "ok")
sys.exit(1 if fails else 0)
