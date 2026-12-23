"""Minimal MCP (Model Context Protocol) stdio client.

Lets Jarvis pick up tools from external MCP servers. Configured in settings.json:

    "mcp_servers": {
      "filesystem": {
        "command": "npx",
        "args": ["-y", "@modelcontextprotocol/server-filesystem", "."],
        "env": {}
      }
    }

Transport is JSON-RPC 2.0 over stdin/stdout, which is the stdio transport every
MCP server supports. No HTTP, no auth, no cloud - servers run as local child
processes, so this stays free.
"""

from __future__ import annotations

import json
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

from .tools.base import CAUTIOUS, Tool, ToolContext, ToolResult, truncate

PROTOCOL_VERSION = "2024-11-05"


class MCPError(RuntimeError):
    pass


class MCPClient:
    """One child process speaking MCP over stdio."""

    def __init__(self, name: str, command: str, args: list[str], env: dict[str, str] | None,
                 cwd: Path, timeout: int = 30):
        self.name = name
        self.command = command
        self.args = args or []
        self.env = env or {}
        self.cwd = Path(cwd)
        self.timeout = timeout
        self.proc: subprocess.Popen | None = None
        self._id = 0
        self._lock = threading.Lock()
        self.server_info: dict[str, Any] = {}
        self.stderr_tail: list[str] = []

    # -- process ---------------------------------------------------------

    def start(self) -> None:
        import os

        argv = [self.command, *self.args]
        full_env = dict(os.environ)
        full_env.update({k: str(v) for k, v in self.env.items()})
        try:
            self.proc = subprocess.Popen(
                argv,
                cwd=str(self.cwd),
                env=full_env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                shell=(os.name == "nt"),  # npx/npm are .cmd shims on Windows
            )
        except (OSError, ValueError) as exc:
            raise MCPError(f"cannot start MCP server '{self.name}': {exc}") from exc

        threading.Thread(target=self._drain_stderr, daemon=True).start()

        init = self._request(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "clientInfo": {"name": "jarvis", "version": "3.0.0"},
            },
        )
        self.server_info = init.get("serverInfo", {})
        self._notify("notifications/initialized", {})

    def _drain_stderr(self) -> None:
        if self.proc is None or self.proc.stderr is None:
            return
        for line in self.proc.stderr:
            self.stderr_tail.append(line.rstrip())
            del self.stderr_tail[:-40]

    def stop(self) -> None:
        if self.proc is None:
            return
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        except OSError:
            pass
        self.proc = None

    # -- JSON-RPC ---------------------------------------------------------

    def _write(self, payload: dict[str, Any]) -> None:
        if self.proc is None or self.proc.stdin is None:
            raise MCPError(f"MCP server '{self.name}' is not running")
        try:
            self.proc.stdin.write(json.dumps(payload) + "\n")
            self.proc.stdin.flush()
        except (OSError, ValueError) as exc:
            raise MCPError(f"MCP server '{self.name}' closed its input: {exc}") from exc

    def _notify(self, method: str, params: dict[str, Any]) -> None:
        self._write({"jsonrpc": "2.0", "method": method, "params": params})

    def _request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self._id += 1
            request_id = self._id
            self._write({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})

            if self.proc is None or self.proc.stdout is None:
                raise MCPError(f"MCP server '{self.name}' has no output stream")

            deadline = time.time() + self.timeout
            while time.time() < deadline:
                line = self.proc.stdout.readline()
                if not line:
                    tail = "\n".join(self.stderr_tail[-6:])
                    raise MCPError(
                        f"MCP server '{self.name}' exited unexpectedly."
                        + (f" stderr:\n{tail}" if tail else "")
                    )
                line = line.strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue  # servers sometimes log plain text to stdout
                if msg.get("id") != request_id:
                    continue  # a notification or an out-of-band response
                if "error" in msg:
                    err = msg["error"]
                    raise MCPError(f"{method} failed: {err.get('message', err)}")
                return msg.get("result") or {}
            raise MCPError(f"MCP server '{self.name}' timed out on {method}")

    # -- API ---------------------------------------------------------------

    def list_tools(self) -> list[dict[str, Any]]:
        return self._request("tools/list", {}).get("tools", [])

    def call_tool(self, name: str, arguments: dict[str, Any]) -> str:
        result = self._request("tools/call", {"name": name, "arguments": arguments})
        parts: list[str] = []
        for item in result.get("content", []):
            if item.get("type") == "text":
                parts.append(item.get("text", ""))
            elif item.get("type") == "resource":
                res = item.get("resource", {})
                parts.append(res.get("text") or f"[resource {res.get('uri', '')}]")
            else:
                parts.append(f"[{item.get('type', 'content')}]")
        body = "\n".join(p for p in parts if p)
        if result.get("isError"):
            return f"Error from MCP tool: {body}"
        return body or "[no content]"


class MCPTool(Tool):
    """Adapts one remote MCP tool into Jarvis's tool interface."""

    def __init__(self, client: MCPClient, spec: dict[str, Any]):
        self.client = client
        self.remote_name = spec.get("name", "")
        self.name = f"mcp__{client.name}__{self.remote_name}"
        base_desc = spec.get("description") or f"Tool '{self.remote_name}' from MCP server '{client.name}'."
        self.description = f"[MCP: {client.name}] {base_desc}"
        schema = spec.get("inputSchema") or {"type": "object", "properties": {}}
        if not isinstance(schema, dict):
            schema = {"type": "object", "properties": {}}
        self.parameters = schema
        # External tools can do anything, so they are gated by default.
        self.read_only = False

    def risk(self, args):
        return CAUTIOUS

    def preview(self, args):
        return f"MCP {self.client.name}.{self.remote_name}"

    def run(self, ctx: ToolContext, args: dict[str, Any]) -> ToolResult:
        try:
            body = self.client.call_tool(self.remote_name, args or {})
        except MCPError as exc:
            return ToolResult.error(str(exc))
        return ToolResult(
            ok=not body.startswith("Error from MCP tool:"),
            content=truncate(body, ctx.config.get("tool_output_limit", 12000)),
            summary=f"mcp {self.client.name}.{self.remote_name}",
        )


class MCPManager:
    def __init__(self, config, console=None):
        self.config = config
        self.console = console
        self.clients: dict[str, MCPClient] = {}
        self.errors: dict[str, str] = {}

    def connect_all(self) -> list[MCPTool]:
        servers = self.config.get("mcp_servers") or {}
        tools: list[MCPTool] = []
        for name, spec in servers.items():
            if not isinstance(spec, dict) or not spec.get("command"):
                self.errors[name] = "missing 'command'"
                continue
            if spec.get("disabled"):
                continue
            client = MCPClient(
                name=name,
                command=str(spec["command"]),
                args=[str(a) for a in (spec.get("args") or [])],
                env=spec.get("env") or {},
                cwd=self.config.project_root,
                timeout=int(spec.get("timeout", 30)),
            )
            try:
                client.start()
                remote = client.list_tools()
            except MCPError as exc:
                self.errors[name] = str(exc)
                client.stop()
                if self.console is not None:
                    self.console.warn(f"MCP '{name}' unavailable: {exc}")
                continue
            self.clients[name] = client
            for spec_item in remote:
                tools.append(MCPTool(client, spec_item))
            if self.console is not None:
                self.console.info(f"MCP '{name}': {len(remote)} tool(s)")
        return tools

    def status(self) -> str:
        lines = []
        for name, client in self.clients.items():
            info = client.server_info.get("name", name)
            lines.append(f"  {name}: connected ({info})")
        for name, err in self.errors.items():
            lines.append(f"  {name}: FAILED - {err}")
        if not lines:
            return "No MCP servers configured. Add them under 'mcp_servers' in settings.json."
        return "\n".join(lines)

    def shutdown(self) -> None:
        for client in self.clients.values():
            client.stop()
        self.clients.clear()
