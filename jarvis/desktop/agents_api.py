"""The /api/agents and /api/voice requests of the window. The token, Host and JSON checks have passed in server.py.

Both parts are app-wide, not of a project, and are made on first use, so starting Jarvis costs nothing extra.
"""
from __future__ import annotations

import os
import re
import tempfile
import threading
import webbrowser
from pathlib import Path
from typing import Any, Callable

from ..agents import chatgpt
from ..agents.hub import Hub
from ..agents.memory import JARVIS
from ..agents.providers import AgentError
from ..agents.vault import VaultError
from ..config import Config, user_config_dir
from ..voice.service import Voice

MAX_IMPORT = 1024 * 1024 * 1024
VOICE_SETTINGS = {"voice_enabled": bool, "voice_language": str, "voice_model": str, "voice_device": str}


class Workspace:
    """Voice input and connected agents of one running app."""

    def __init__(self, project_config: Callable[[], Config | None], publish: Callable[..., Any]):
        self._project_config, self._publish = project_config, publish
        self._own: Config | None = None
        self._lock = threading.Lock()
        self._hub: Hub | None = None
        self.voice = Voice(lambda key: self.config().get(key))

    def config(self) -> Config:
        """The open project's settings; without a project, the user's own."""
        found = self._project_config()
        if found is None:
            found = self._own = self._own or Config.load(user_config_dir())
        return found

    def offline(self) -> bool:
        return str(self.config().get("web_mode", "on_request")).lower() == "offline"

    @property
    def hub(self) -> Hub:
        with self._lock:
            if self._hub is None:
                self._hub = Hub(user_config_dir() / "agents", self._publish, offline=self.offline)
            return self._hub

    def shutdown(self) -> None:
        self.voice.shutdown()
        with self._lock:
            if self._hub is not None:
                self._hub.close()
                self._hub = None

    # -- requests ------------------------------------------------------------------------------------

    def read_request(self, path: str, arg: Callable[..., str]) -> dict[str, Any] | None:
        return self._answer(self._read, path, arg)

    def take_request(self, path: str, body: dict[str, Any]) -> dict[str, Any] | None:
        return self._answer(self._take, path, body)

    @staticmethod
    def _answer(what: Callable[..., Any], *args: Any) -> dict[str, Any] | None:
        """None: no such request. A problem the user can act on is an answer with its text, not a crash."""
        try:
            out = what(*args)
        except AgentError as exc:
            return {"ok": False, **exc.as_dict()}
        except (ValueError, VaultError) as exc:
            return {"ok": False, "error": str(exc)[:1].upper() + str(exc)[1:]}
        return None if out is None else {"ok": True, **out}

    def _read(self, path: str, arg: Callable[..., str]) -> dict[str, Any] | None:
        if path == "/api/voice":
            return self.voice.about()
        if path == "/api/voice/tick":
            return self.voice.tick(arg("id"))
        hub = self.hub
        if path == "/api/agents":
            return {"agents": hub.agents(), "jarvis": hub.jarvis_view(), "providers": hub.catalogue(), "panels": hub.panels(),
                    "offline": self.offline()}
        if path == "/api/agents/chats":
            return {"chats": hub.chats(arg("agent"))}
        if path == "/api/agents/chat":
            return {"chat": hub.chat(arg("id"))}
        if path == "/api/agents/panel":
            return {"chats": hub.panel(arg("id"))}
        if path == "/api/agents/memory":
            return hub.memory_view(**_filters(arg), offset=_number(arg("offset")), limit=100)
        if path == "/api/agents/memory/item":
            return {"memory": hub.memory.get(arg("id"))}
        return None

    def _take(self, path: str, body: dict[str, Any]) -> dict[str, Any] | None:
        text = lambda k: str(body.get(k) or "")  # noqa: E731
        ids = [str(i) for i in body.get("ids") or []] if isinstance(body.get("ids"), list) else []
        if path == "/api/voice/start":
            return self.voice.start()
        if path == "/api/voice/stop":
            return self.voice.stop(text("id"))
        if path == "/api/voice/cancel":
            return self.voice.cancel(text("id"))
        if path == "/api/voice/settings":
            for key, kind in VOICE_SETTINGS.items():
                if key in body:
                    self.config().save_user_setting(key, kind(body[key]))
            return self.voice.about()
        hub, name = self.hub, path.removeprefix("/api/agents/")
        agent, chat = text("agent"), text("chat")
        if name == "save":
            given = {k: body[k] for k in ("provider", "name", "model", "base_url", "instructions", "auth", "max_tokens", "enabled") if k in body}
            return {"agent": hub.save_agent(agent, secret=text("key"), **given)}
        if name == "test":
            return hub.test(agent)
        if name == "disconnect":
            return hub.disconnect(agent)
        if name == "remove":
            return hub.remove(agent)
        if name == "signin":
            hub.sign_in(agent)
            return {}
        if name == "signin/cancel":
            hub.cancel_sign_in(agent)
            return {}
        if name == "notice":
            hub.notice_seen()
            return {}
        if name == "open":                                     # a page of the provider, in the user's own browser; never an address from the request
            pages = {p["id"]: p["key_url"] for p in hub.catalogue()} | {"chatgpt_usage": chatgpt.USAGE_PAGE}
            return {"opened": bool(pages.get(text("page")) and webbrowser.open(pages[text("page")]))}
        if name == "send":
            return hub.send(agent, text("text"), chat)
        if name == "retry":
            return hub.retry(chat)
        if name == "stop":
            return {"stopped": hub.stop(chat)}
        if name == "chat/rename":
            hub.rename_chat(chat, text("title"))
            return {}
        if name == "chat/delete":
            hub.delete_chat(chat)
            return {}
        if name == "compare":
            return hub.compare(text("text"), ids)
        if name == "review":
            return hub.review(ids, agent)
        if name == "memory/add":
            return hub.remember(text("category"), text("content"), text("message"))
        if name == "memory/edit":
            return {"memory": hub.memory.edit(text("id"), content=body.get("content"), category=body.get("category"))}
        if name in ("memory/status", "memory/delete"):
            if isinstance(body.get("matching"), dict):         # every memory the window's filter shows, also beyond the first page
                ids = hub.memory.matching(**_filters(lambda k: str(body["matching"].get(k) or "")))
            return {"changed": hub.memory.delete(ids) if name.endswith("delete") else hub.memory.set_status(ids, text("status"))}
        if name == "memory/resolve":
            hub.memory.resolve(text("a"), text("b"), text("keep"))
            return {}
        if name == "memory/grant":
            allowed = body.get("allowed")
            if agent != JARVIS:                               # Jarvis's own permissions are kept apart from every agent's
                hub._agent(agent)
            hub.memory.grant(agent, text("kind"), text("target"), None if allowed is None else bool(allowed))
            return {"agent": hub.jarvis_view() if agent == JARVIS else hub.agent_view(agent)}
        if name == "import/text":
            return hub.import_text(text("text"), text("provider"))
        if name == "import/jarvis":
            return hub.import_jarvis(user_config_dir() / "memory.db")
        return None

    def import_upload(self, stream: Any, length: int, name: str, provider: str, again: bool) -> dict[str, Any]:
        """An export the user chose. It is kept only while it is read; memories remember its name, not a copy of it."""
        if length <= 0 or length > MAX_IMPORT:
            return {"ok": False, "error": "The file is empty." if length <= 0 else "The file is larger than 1 GB."}
        folder = self.hub.home / "incoming"
        folder.mkdir(exist_ok=True)
        fd, temp = tempfile.mkstemp(dir=folder)
        try:
            with os.fdopen(fd, "wb") as out:
                left = length
                while left > 0 and (chunk := stream.read(min(1 << 20, left))):
                    out.write(chunk)
                    left -= len(chunk)
            if left:
                return {"ok": False, "error": "The upload was cut short."}
            name = re.sub(r"[\x00-\x1f]", "", name)[:200] or "file"
            return self._answer(lambda: self.hub.import_file(Path(temp), name, provider, again)) or {}
        finally:
            Path(temp).unlink(missing_ok=True)


def _filters(arg: Callable[..., str]) -> dict[str, str]:
    return {k: arg(k) for k in ("category", "status", "provider", "query", "source")}


def _number(text: str) -> int:
    return int(text) if text.isdigit() else 0
