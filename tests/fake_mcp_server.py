#!/usr/bin/env python
"""A minimal MCP server over stdio, used to test Jarvis's MCP client offline.

Implements just enough of the protocol: initialize, tools/list, tools/call.
"""

import json
import sys

TOOLS = [
    {
        "name": "echo",
        "description": "Echo the text back.",
        "inputSchema": {
            "type": "object",
            "properties": {"text": {"type": "string"}},
            "required": ["text"],
        },
    },
    {
        "name": "add",
        "description": "Add two numbers.",
        "inputSchema": {
            "type": "object",
            "properties": {"a": {"type": "number"}, "b": {"type": "number"}},
            "required": ["a", "b"],
        },
    },
]


def respond(request_id, result):
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": request_id, "result": result}) + "\n")
    sys.stdout.flush()


def error(request_id, message):
    sys.stdout.write(
        json.dumps({"jsonrpc": "2.0", "id": request_id, "error": {"code": -32000, "message": message}}) + "\n"
    )
    sys.stdout.flush()


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue

        method = msg.get("method")
        request_id = msg.get("id")

        if method == "initialize":
            respond(request_id, {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "fake-mcp", "version": "1.0"},
            })
        elif method == "notifications/initialized":
            continue  # a notification has no reply
        elif method == "tools/list":
            respond(request_id, {"tools": TOOLS})
        elif method == "tools/call":
            params = msg.get("params") or {}
            name = params.get("name")
            args = params.get("arguments") or {}
            if name == "echo":
                respond(request_id, {"content": [{"type": "text", "text": f"echo: {args.get('text', '')}"}]})
            elif name == "add":
                total = (args.get("a") or 0) + (args.get("b") or 0)
                respond(request_id, {"content": [{"type": "text", "text": str(total)}]})
            elif name == "explode":
                respond(request_id, {"content": [{"type": "text", "text": "it broke"}], "isError": True})
            else:
                error(request_id, f"unknown tool {name}")
        elif request_id is not None:
            error(request_id, f"unknown method {method}")


if __name__ == "__main__":
    main()
