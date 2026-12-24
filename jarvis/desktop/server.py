"""The local interface between the desktop window and the Jarvis backend.

Standard library only: `ThreadingHTTPServer` for requests, Server-Sent Events
for streaming. SSE rather than WebSockets because every stream here flows one
way (backend to window) and every action is a short request the other way;
SSE reconnects by itself and carries the last event id, which the event bus
uses to replay what the window missed (bus.py).

Security, for a server that can run commands and move files:

* It listens on 127.0.0.1 only, on a port chosen at launch.
* Every API request must carry the launch token (generated per run, handed to
  the window in the URL fragment, which browsers never send to servers).
* The Host header must be 127.0.0.1/localhost on this port, which defeats
  DNS-rebinding pages that try to reach a localhost server by name.
* Requests that change anything must be JSON (or carry a custom header):
  a plain HTML form on another site cannot send either without a CORS
  preflight, and this server answers no preflight.
* Static files are served only from the web/ folder, by exact name.
"""

from __future__ import annotations

import hmac
import json
import mimetypes
import os
import re
import secrets
import shutil
import sys
import threading
import time
import uuid
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlparse

from .. import commands as cmdmod
from ..repo import RepoQuery
from ..repo import report as repo_report
from .agents_api import Workspace
from .bus import EventBus
from .fsops import FileOpError
from .host import ProjectHost, desktop_home, read_desktop_state, update_desktop_state
from . import tree as treemod
from .sysmap import SystemMap

WEB = Path(__file__).resolve().parent / "web"
MAX_UPLOAD = 25 * 1024 * 1024
MAX_JSON = 4 * 1024 * 1024


class DesktopApp:
    """Server-side state: the event bus and the open project."""

    def __init__(self, *, token: str | None = None, provider_factory: Callable | None = None,
                 watch_interval: float = 1.0, config_overrides: dict[str, Any] | None = None,
                 connect: bool = True):
        self.token = token or secrets.token_urlsafe(24)
        self._entry: tuple[str, float] = ("", 0.0)         # a code that opens one page, and until when
        self.bus = EventBus()
        self.provider_factory = provider_factory
        self.watch_interval = watch_interval
        self.config_overrides = config_overrides or {}
        self.connect = connect
        self.host: ProjectHost | None = None
        self._lock = threading.Lock()
        self.viewers = 0                           # open pages
        self.started = time.time()
        self.sysmap = SystemMap(desktop_home() / "sysmap.db", self.bus.publish)
        self.workspace = Workspace(lambda: self.host.config if self.host else None, self.bus.publish)

    def entry_code(self) -> str:
        """For the address of the window where other users can read the command lines of programs (Linux). It works once and for
        two minutes; the page exchanges it for the token, which no command line ever holds."""
        with self._lock:
            self._entry = (secrets.token_urlsafe(24), time.monotonic() + 120)
            return self._entry[0]

    def enter(self, code: str) -> str:
        with self._lock:
            (right, until), self._entry = self._entry, ("", 0.0)
        return self.token if right and time.monotonic() < until and hmac.compare_digest(code.encode(), right.encode()) else ""

    def watching(self, change: int) -> None:
        with self._lock:
            self.viewers += change

    # -- projects ------------------------------------------------------------------

    def state_path(self) -> Path:
        return desktop_home() / "state.json"

    def load_state(self) -> dict[str, Any]:
        return read_desktop_state()

    def save_state(self, **changes: Any) -> None:
        update_desktop_state(lambda state: state.update(changes))

    def open_project(self, path: str) -> dict[str, Any]:
        root = Path(os.path.expanduser(path or "")).resolve()
        if not root.is_dir():
            return {"ok": False, "error": f"no such folder: {root}"}
        with self._lock:
            if self.host is not None:
                if self.host.busy:
                    return {"ok": False, "error": "Jarvis is working in the current project; "
                                                  "cancel or finish the task first"}
                if self.host.root == root:
                    return {"ok": True, "project": str(root), "already": True}
                self.host.close()
            self.host = ProjectHost(root, self.bus.publish, provider_factory=self.provider_factory,
                                    config_overrides=self.config_overrides,
                                    watch_interval=self.watch_interval)
            self.host.start(connect=self.connect)
        def remember(state: dict[str, Any]) -> None:
            recent = [p for p in state.get("recent", []) if p != str(root)]
            state.update(recent=[str(root), *recent][:12], last=str(root))
        update_desktop_state(remember)
        self.bus.publish("project_opened", project=str(root), name=root.name)
        return {"ok": True, "project": str(root)}

    def shutdown(self) -> None:
        self.sysmap.stop_index()
        self.workspace.shutdown()
        with self._lock:
            if self.host is not None:
                self.host.close()
                self.host = None


def make_handler(app: DesktopApp, port_ref: dict[str, int]):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "JarvisDesktop"

        def log_message(self, fmt, *args):     # quiet: the console is the user's
            return

        # -- helpers -------------------------------------------------------------

        def _send(self, status: int, body: bytes, ctype: str, extra: dict[str, str] | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, data: Any, status: int = 200) -> None:
            self._send(status, json.dumps(data, default=str, ensure_ascii=False).encode("utf-8"),
                       "application/json; charset=utf-8")

        def _error(self, status: int, message: str) -> None:
            self._json({"ok": False, "error": message}, status)

        def _host_ok(self) -> bool:
            host = (self.headers.get("Host") or "").lower()
            port = port_ref.get("port")
            return host in (f"127.0.0.1:{port}", f"localhost:{port}")

        def _token_ok(self, query: dict[str, list[str]]) -> bool:
            given = self.headers.get("X-Jarvis-Token") or (query.get("token") or [""])[0]
            return bool(given) and hmac.compare_digest(given, app.token)

        def _body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_JSON:
                raise ValueError("request too large")
            raw = self.rfile.read(length) if length else b"{}"
            data = json.loads(raw.decode("utf-8") or "{}")
            if not isinstance(data, dict):
                raise ValueError("expected a JSON object")
            return data

        def _host(self) -> ProjectHost:
            if app.host is None:
                raise LookupError("no project is open")
            return app.host

        # -- dispatch --------------------------------------------------------------

        def do_GET(self):
            if not self._host_ok():
                return self._error(421, "unexpected Host header")
            url = urlparse(self.path)
            query = parse_qs(url.query)
            if not url.path.startswith("/api/"):
                return self._static(url.path)
            if url.path == "/api/health":
                return self._json({"ok": True, "pid": os.getpid(), "uptime": time.time() - app.started})
            if not self._token_ok(query):
                return self._error(401, "missing or wrong token")
            try:
                return self._get(url.path, query)
            except LookupError as exc:
                return self._error(409, str(exc))
            except Exception as exc:
                return self._error(500, f"{type(exc).__name__}: {exc}")

        def do_POST(self):
            if not self._host_ok():
                return self._error(421, "unexpected Host header")
            url = urlparse(self.path)
            query = parse_qs(url.query)
            if url.path == "/api/enter" and "application/json" in (self.headers.get("Content-Type") or ""):
                try:
                    token = app.enter(str(self._body().get("code") or ""))
                except ValueError:
                    token = ""
                return self._json({"ok": True, "token": token}) if token else self._error(401, "this entry code was used or is too old")
            if not self._token_ok(query):
                return self._error(401, "missing or wrong token")
            try:
                if url.path == "/api/upload":
                    return self._upload()
                if url.path == "/api/agents/import":       # raw like an attachment; the token header cannot come from a form
                    self.close_connection = True           # what a refused upload left unread must not become the next request
                    return self._json(app.workspace.import_upload(self.rfile, int(self.headers.get("Content-Length") or 0),
                                                                  unquote(self.headers.get("X-File-Name") or ""),
                                                                  (query.get("provider") or [""])[0], "again" in query))
                if "application/json" not in (self.headers.get("Content-Type") or ""):
                    return self._error(415, "send JSON")
                return self._post(url.path, self._body())
            except LookupError as exc:
                return self._error(409, str(exc))
            except (ValueError, json.JSONDecodeError) as exc:
                return self._error(400, str(exc))
            except Exception as exc:
                return self._error(500, f"{type(exc).__name__}: {exc}")

        def do_OPTIONS(self):           # no CORS: cross-site requests stay blocked
            self._error(405, "not allowed")

        # -- static --------------------------------------------------------------------

        def _static(self, path: str) -> None:
            name = "index.html" if path in ("/", "/index.html") else path.lstrip("/")
            if not re.fullmatch(r"[\w.-]+(/[\w.-]+)*", name) or ".." in name:
                return self._error(404, "not found")
            target = (WEB / name).resolve()
            if WEB not in target.parents or not target.is_file():
                return self._error(404, "not found")
            ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
            if ctype.startswith("text/") or ctype in ("application/javascript",):
                ctype += "; charset=utf-8"
            self._send(200, target.read_bytes(), ctype, {
                "Content-Security-Policy": "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                                           "img-src 'self' data: blob:; connect-src 'self'"})

        # -- GET -------------------------------------------------------------------------

        def _get(self, path: str, q: dict[str, list[str]]) -> None:
            arg = lambda k, d="": (q.get(k) or [d])[0]  # noqa: E731
            if path == "/api/events":
                return self._events(int(self.headers.get("Last-Event-ID") or arg("after", "0") or 0))
            if path == "/api/state":
                state = app.load_state()
                host = app.host
                return self._json({"ok": True, "recent": state.get("recent", []), "last": state.get("last"),
                                   "ui": state.get("ui", {}), "last_event": app.bus.last_id,
                                   "status": host.status() if host else None})
            if path == "/api/browse":
                return self._json(_browse(arg("path")))
            if path.startswith("/api/sys/"):
                return self._sys_get(path.rsplit("/", 1)[-1], arg)
            if path.startswith(("/api/agents", "/api/voice")):
                out = app.workspace.read_request(path, arg)
                return self._json(out) if out is not None else self._error(404, "unknown endpoint")
            host = self._host()
            if path == "/api/status":
                return self._json(host.status())
            if path == "/api/transcript":
                before = arg("before")
                return self._json({"ok": True, **host.history(int(before) if before.isdigit() else None),
                                   **({} if before else {"messages": host.transcript()})})
            if path == "/api/sessions":
                return self._json({"ok": True, "sessions": host.sessions()})
            if path == "/api/models":
                return self._json({"ok": True, "models": host.models(), "current": host.config.get("model")})
            if path == "/api/commands":
                custom = cmdmod.discover_custom(host.root)
                return self._json({"ok": True, "commands": [
                    {"name": c.name, "usage": c.usage, "summary": c.summary}
                    for c in sorted(cmdmod.REGISTRY.values(), key=lambda c: c.name)] + [
                    {"name": n, "usage": "", "summary": f"custom command ({p.name})"}
                    for n, p in sorted(custom.items())]})
            if path == "/api/settings":
                return self._json({"ok": True, "settings": host.config.as_dict(),
                                   "user_settings": str(host.config.sessions_dir.parent / "settings.json")})
            if path == "/api/tree":
                return self._json(host.tree())
            if path == "/api/fs/list":
                return self._json({"ok": True, "nodes": treemod.list_dir(host.root, _safe_rel(host, arg("path")))})
            if path == "/api/file":
                return self._json(host.read_file(arg("path")))
            if path == "/api/image":
                # Raster images inside the project only (generated pictures,
                # previews). Fetched with the token header and shown as a blob
                # URL, so the token never appears in an <img src>.
                try:
                    rel_path = _safe_rel(host, arg("path"))
                except (FileOpError, ValueError) as exc:
                    return self._error(400, str(exc))
                target = host.root / rel_path
                ctype = _IMAGE_TYPES.get(target.suffix.lower())
                if not rel_path or ctype is None:
                    return self._error(415, "not a png, jpeg, webp, gif or bmp image")
                if not target.is_file():
                    return self._error(404, "no such image")
                if target.stat().st_size > 30 * 1024 * 1024:
                    return self._error(413, "image larger than 30 MB")
                return self._send(200, target.read_bytes(), ctype)
            if path == "/api/pdf-page":
                # One page of a PDF Jarvis read, rendered for the preview: a
                # PDF inside the project, or one attached to the conversation.
                target = _pdf_target(host, arg("path"))
                if target is None:
                    return self._error(400, "only PDFs in the project or attached to the chat")
                try:
                    from ..pdf import render_page_png
                    png = render_page_png(target, int(arg("page") or 1),
                                          long_side=max(200, min(2000, int(arg("w") or 900))))
                except ValueError as exc:
                    return self._error(400, str(exc))
                except Exception as exc:           # pypdfium2 missing, damaged file
                    return self._error(422, str(exc).splitlines()[0][:200] if str(exc) else "cannot render")
                return self._send(200, png, "image/png")
            if path == "/api/control":
                desk = getattr(host.agent, "_desktop_session", None)
                return self._json({"ok": True, **(desk.panel() if desk else {"actions": [], "workflows": []})})
            if path == "/api/control/shot":
                # A picture of the screen, by the exact name Jarvis gave it. Token-protected like every /api path.
                name = arg("name")
                if not re.fullmatch(r"shot-\d{6}-\d+\.png", name):
                    return self._error(400, "no such picture")
                from ..control.session import control_home
                target = control_home(host.config) / "shots" / name
                if not target.is_file():
                    return self._error(404, "that picture is no longer kept")
                return self._send(200, target.read_bytes(), "image/png")
            if path == "/api/graph":
                return self._json(host.project_graph())
            if path == "/api/deps":
                return self._json(host.dependency_graph(_safe_rel(host, arg("path"))))
            if path == "/api/changes":
                ids = [i for i in arg("ids").split(",") if i] or None
                return self._json(host.changes(ids))
            if path == "/api/diff":
                return self._json(host.tracker.diff(arg("record"), arg("path")))
            if path == "/api/search":
                rq = RepoQuery(host.index)
                hits, base, added = rq.search(arg("q"), limit=30)
                return self._json({"ok": True, "terms": base, "related": added,
                                   "hits": [h.__dict__ for h in hits]})
            if path == "/api/symbol":
                return self._json({"ok": True, "text": repo_report.symbol_report(RepoQuery(host.index), arg("name"))})
            if path == "/api/repair/unresolved":
                return self._json({"ok": True, "unresolved": host.repair.unresolved_now()})
            if path == "/api/layout":
                try:
                    data = json.loads((host.store / "layout.json").read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    data = {}
                return self._json({"ok": True, "layout": data})
            if path == "/api/trash":
                return self._json({"ok": True, **host.fileops.trash_info()})
            return self._error(404, "unknown endpoint")

        # -- POST ------------------------------------------------------------------------

        def _sys_get(self, what: str, arg) -> None:
            """The whole-computer map. Looking only: there is no request that changes a file."""
            sysmap = app.sysmap
            number = lambda k, d: int(arg(k)) if arg(k).isdigit() else d  # noqa: E731
            try:
                if what == "drives":
                    return self._json({"ok": True, "drives": sysmap.drives(), "index": sysmap.progress})
                if what == "list":
                    return self._json(sysmap.list(arg("path"), number("offset", 0), number("limit", 60), arg("include")))
                if what == "info":
                    return self._json(sysmap.info(arg("path")))
                if what == "relations":
                    return self._json(sysmap.relations(arg("path")))
                if what == "status":
                    return self._json(sysmap.status())
                if what == "search":
                    return self._json(sysmap.search(arg("q"), arg("root")))
                if what == "recent":
                    return self._json(sysmap.recent(arg("root")))
            except ValueError as exc:
                return self._error(400, str(exc))
            return self._error(404, "unknown endpoint")

        def _sys_post(self, what: str, body: dict[str, Any]) -> None:
            if what == "index":
                drives = body.get("drives")
                return self._json(app.sysmap.start_index([str(d) for d in drives] if isinstance(drives, list) else []))
            if what == "stop":
                return self._json(app.sysmap.stop_index())
            if what == "forget":
                return self._json(app.sysmap.forget())
            if what == "changed":
                seen = body.get("seen")
                if not isinstance(seen, dict):
                    return self._error(400, "seen must be an object")
                try:
                    return self._json({"ok": True, "changed": app.sysmap.changed(seen)})
                except ValueError as exc:
                    return self._error(400, str(exc))
            return self._error(404, "unknown endpoint")

        def _post(self, path: str, body: dict[str, Any]) -> None:
            if path.startswith("/api/sys/"):
                return self._sys_post(path.rsplit("/", 1)[-1], body)
            if path.startswith(("/api/agents/", "/api/voice/")):
                out = app.workspace.take_request(path, body)
                return self._json(out) if out is not None else self._error(404, "unknown endpoint")
            if path == "/api/project/open":
                return self._json(app.open_project(str(body.get("path", ""))))
            if path == "/api/ui":
                ui = {k: v for k, v in body.items() if isinstance(k, str)}
                update_desktop_state(lambda state: state.setdefault("ui", {}).update(ui))
                return self._json({"ok": True})
            host = self._host()
            if path == "/api/prompt":
                atts = [_attachment(a) for a in body.get("attachments") or []]
                return self._json(host.submit(str(body.get("text", "")), [a for a in atts if a],
                                              str(body["as"]) if body.get("as") else None))
            if path == "/api/queue":
                return self._json(host.queue_action(str(body.get("id", "")), str(body.get("action", ""))))
            if path == "/api/task/resume":
                return self._json(host.resume_task(str(body.get("id", ""))))
            if path == "/api/pause":
                return self._json(host.pause())
            if path == "/api/resume":
                return self._json(host.resume())
            if path == "/api/cancel":
                return self._json(host.cancel())
            if path == "/api/open-image":
                # Open a project image in the system's default viewer, or show
                # it in Explorer. Images only: this never launches a program.
                try:
                    rel_path = _safe_rel(host, str(body.get("path", "")))
                except (FileOpError, ValueError) as exc:
                    return self._error(400, str(exc))
                target = host.root / rel_path
                if not rel_path or target.suffix.lower() not in _IMAGE_TYPES or not target.is_file():
                    return self._error(404, "no such image in the project")
                return self._json(_open_in_os(target, reveal=bool(body.get("reveal"))))
            if path == "/api/approve":
                return self._json(host.approve(str(body.get("id", "")), str(body.get("answer", ""))))
            if path == "/api/session/open":
                return self._json(host.open_session(str(body.get("id", ""))))
            if path == "/api/session/delete":
                return self._json(host.delete_session(str(body.get("id", ""))))
            if path == "/api/session/delete-all":
                # The project is named by the request, so a window that still shows another project deletes nothing here.
                if body.get("confirm") is not True or str(body.get("project", "")) != str(host.root):
                    return self._error(400, "deleting all conversations needs confirmation for the open project")
                return self._json(host.delete_all_sessions())
            if path == "/api/session/new":
                return self._json(host.new_session())
            if path == "/api/model":
                name = re.sub(r"[^\w.:/-]", "", str(body.get("name", "")))
                return self._json(host.submit(f"/model {name}" + (" --save" if body.get("save") else "")))
            if path == "/api/mode":
                mode = str(body.get("mode", ""))
                if host.agent is None:
                    return self._error(409, "the agent is not ready")
                try:
                    host.agent.permissions.set_mode(mode)
                except ValueError as exc:
                    return self._error(400, str(exc))
                app.bus.publish("status", **host.status())
                return self._json({"ok": True, "mode": mode})
            if path == "/api/settings":
                key = str(body.get("key", ""))
                if not re.fullmatch(r"[\w.]+", key):
                    return self._error(400, "bad setting name")
                saved = host.config.save_user_setting(key, body.get("value"))
                return self._json({"ok": True, "saved_to": str(saved)})
            if path.startswith("/api/fs/"):
                return self._json(host.file_op(path.rsplit("/", 1)[-1], body))
            if path == "/api/repair/apply":
                edits = body.get("edits")
                return self._json(host.apply_repair(str(body.get("plan", "")),
                                                    list(edits) if isinstance(edits, list) else None,
                                                    run_tests=bool(body.get("run_tests", True))))
            if path == "/api/repair/undo":
                backups = body.get("backups") or {}
                if not isinstance(backups, dict):
                    return self._error(400, "backups must be an object")
                try:
                    return self._json(host.undo_repair({str(k): str(v) for k, v in backups.items()}))
                except FileOpError as exc:
                    return self._error(400, exc.message)
            if path == "/api/terminal/run":
                job = host.terminal.run(str(body.get("command", "")))
                return self._json({"ok": True, "job": job.id})
            if path == "/api/terminal/kill":
                return self._json({"ok": host.terminal.kill(str(body.get("job", "")))})
            if path == "/api/layout":
                positions = body.get("layout") or {}
                tmp = host.store / "layout.tmp"
                tmp.write_text(json.dumps(positions), encoding="utf-8")
                os.replace(tmp, host.store / "layout.json")
                return self._json({"ok": True})
            if path == "/api/agent/reconnect":
                if host.agent_state == "starting":
                    return self._json({"ok": False, "error": "already starting"})
                threading.Thread(target=host.connect_agent, daemon=True).start()
                return self._json({"ok": True})
            return self._error(404, "unknown endpoint")

        # -- uploads -------------------------------------------------------------------------

        def _upload(self) -> None:
            name = os.path.basename(self.headers.get("X-File-Name") or "")
            name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .") or "attachment"
            length = int(self.headers.get("Content-Length") or 0)
            if length > MAX_UPLOAD:
                return self._error(413, f"attachments are limited to {MAX_UPLOAD // (1024 * 1024)} MB")
            att_id = uuid.uuid4().hex[:12]
            folder = desktop_home() / "attachments" / att_id
            folder.mkdir(parents=True, exist_ok=True)
            target = folder / name
            remaining = length
            with open(target, "wb") as fh:
                while remaining > 0:
                    chunk = self.rfile.read(min(65536, remaining))
                    if not chunk:
                        break
                    fh.write(chunk)
                    remaining -= len(chunk)
            if remaining:
                shutil.rmtree(folder, ignore_errors=True)
                return self._error(400, "upload was cut short")
            return self._json({"ok": True, "id": att_id, "name": name, "size": length})

        # -- events ----------------------------------------------------------------------------

        def _events(self, after: int) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Connection", "keep-alive")
            self.end_headers()
            items, gap = app.bus.since(after)
            app.watching(1)
            try:
                if gap:
                    self.wfile.write(app.bus.encode(app.bus.last_id, "resync", {"reason": "missed events"}))
                    items = []
                    after = app.bus.last_id
                for seq, kind, data in items:
                    self.wfile.write(app.bus.encode(seq, kind, data))
                    after = seq
                self.wfile.flush()
                while True:
                    items = app.bus.wait(after, 15.0)
                    if not items:
                        self.wfile.write(b": ping\n\n")
                    for seq, kind, data in items:
                        self.wfile.write(app.bus.encode(seq, kind, data))
                        after = seq
                    self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                return
            finally:
                app.watching(-1)

    return Handler


_IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                ".webp": "image/webp", ".gif": "image/gif", ".bmp": "image/bmp"}


def _open_in_os(target: Path, reveal: bool = False) -> dict[str, Any]:
    import subprocess
    try:
        if os.name == "nt":
            if reveal:
                subprocess.Popen(["explorer", "/select,", str(target)])
            else:
                os.startfile(str(target))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", "-R", str(target)] if reveal else ["open", str(target)])
        else:
            subprocess.Popen(["xdg-open", str(target.parent if reveal else target)])
    except OSError as exc:
        return {"ok": False, "error": f"could not open it: {exc}"}
    return {"ok": True}


def _safe_rel(host: ProjectHost, rel: str) -> str:
    """Validate a path the same way file operations do; return it normalised."""
    if rel in ("", "."):
        return ""
    return host.fileops.rel(host.fileops.resolve(rel, internal=False))


def _pdf_target(host: ProjectHost, raw: str) -> Path | None:
    """A .pdf inside the project or the desktop's attachment folder, else None."""
    if not raw or not raw.lower().endswith(".pdf"):
        return None
    try:
        p = Path(raw)
        if not p.is_absolute():
            p = host.root / _safe_rel(host, raw)
        p = p.resolve()
    except (FileOpError, ValueError, OSError):
        return None
    for base in (host.root, desktop_home() / "attachments"):
        try:
            p.relative_to(Path(base).resolve())
            return p if p.is_file() else None
        except ValueError:
            continue
    return None


def _attachment(ref: Any) -> dict[str, Any] | None:
    if not isinstance(ref, dict):
        return None
    att_id = str(ref.get("id", ""))
    if not re.fullmatch(r"[0-9a-f]{12}", att_id):
        return None
    folder = desktop_home() / "attachments" / att_id
    files = list(folder.glob("*")) if folder.is_dir() else []
    if not files:
        return None
    return {"path": str(files[0]), "name": files[0].name}


def _browse(path: str) -> dict[str, Any]:
    """Folders only, for choosing a project. Read-only."""
    if not path:
        if os.name == "nt":
            import string
            drives = [f"{d}:\\" for d in string.ascii_uppercase if os.path.exists(f"{d}:\\")]
            return {"ok": True, "path": "", "parent": None,
                    "dirs": [{"name": d, "path": d} for d in drives], "home": str(Path.home())}
        path = "/"
    p = Path(os.path.expanduser(path)).resolve()
    if not p.is_dir():
        return {"ok": False, "error": "not a folder"}
    dirs = []
    try:
        for e in sorted(os.scandir(p), key=lambda e: e.name.lower()):
            if e.is_dir(follow_symlinks=False) and not e.name.startswith(("$", ".")):
                dirs.append({"name": e.name, "path": str(Path(e.path))})
    except OSError as exc:
        return {"ok": False, "error": str(exc)}
    return {"ok": True, "path": str(p), "parent": str(p.parent) if p.parent != p else "",
            "dirs": dirs[:500], "home": str(Path.home())}


class _QuietServer(ThreadingHTTPServer):
    """A window that closes or reloads drops its connections; that is not an error."""

    def handle_error(self, request, client_address):
        if isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):
            return
        super().handle_error(request, client_address)


class DesktopServer:
    def __init__(self, app: DesktopApp, port: int = 0):
        self.app = app
        self.port_ref: dict[str, int] = {}
        self.httpd = _QuietServer(("127.0.0.1", port), make_handler(app, self.port_ref))
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.port_ref["port"] = self.port
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/#token={self.app.token}"

    def start(self) -> None:
        self._thread = threading.Thread(target=self.httpd.serve_forever, name="jarvis-http", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.app.shutdown()
