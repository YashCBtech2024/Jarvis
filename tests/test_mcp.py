"""MCP client tests against a real child process - no network involved."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from jarvis.mcp import MCPManager, MCPClient, MCPError

SERVER = Path(__file__).parent / "fake_mcp_server.py"


@pytest.fixture
def mcp_config(config):
    config.set(
        "mcp_servers",
        {"demo": {"command": sys.executable, "args": [str(SERVER)]}},
    )
    return config


def test_connects_and_lists_tools(mcp_config):
    manager = MCPManager(mcp_config)
    try:
        tools = manager.connect_all()
        assert not manager.errors, manager.errors
        names = sorted(t.name for t in tools)
        assert names == ["mcp__demo__add", "mcp__demo__echo"]
        assert manager.clients["demo"].server_info["name"] == "fake-mcp"
    finally:
        manager.shutdown()


def test_remote_tool_executes(mcp_config, ctx):
    manager = MCPManager(mcp_config)
    try:
        tools = {t.name: t for t in manager.connect_all()}
        result = tools["mcp__demo__add"].run(ctx, {"a": 2, "b": 40})
        assert result.ok
        assert "42" in result.content

        echoed = tools["mcp__demo__echo"].run(ctx, {"text": "hello"})
        assert echoed.ok
        assert "echo: hello" in echoed.content
    finally:
        manager.shutdown()


def test_remote_error_is_reported_not_raised(mcp_config, ctx):
    manager = MCPManager(mcp_config)
    try:
        manager.connect_all()
        client = manager.clients["demo"]
        body = client.call_tool("explode", {})
        assert "Error from MCP tool" in body
    finally:
        manager.shutdown()


def test_unknown_remote_tool_raises_mcp_error(mcp_config):
    manager = MCPManager(mcp_config)
    try:
        manager.connect_all()
        with pytest.raises(MCPError, match="unknown tool"):
            manager.clients["demo"].call_tool("does_not_exist", {})
    finally:
        manager.shutdown()


def test_schema_is_exposed_to_the_model(mcp_config):
    manager = MCPManager(mcp_config)
    try:
        tools = {t.name: t for t in manager.connect_all()}
        spec = tools["mcp__demo__add"].spec()
        assert spec["function"]["parameters"]["required"] == ["a", "b"]
        assert "[MCP: demo]" in spec["function"]["description"]
    finally:
        manager.shutdown()


def test_failing_server_is_recorded_not_fatal(config):
    config.set("mcp_servers", {"broken": {"command": "definitely-not-a-real-binary-xyz"}})
    manager = MCPManager(config)
    try:
        tools = manager.connect_all()
        assert tools == []
        assert "broken" in manager.errors
        assert "FAILED" in manager.status()
    finally:
        manager.shutdown()


def test_server_missing_command_is_skipped(config):
    config.set("mcp_servers", {"bad": {"args": ["x"]}})
    manager = MCPManager(config)
    assert manager.connect_all() == []
    assert manager.errors["bad"] == "missing 'command'"


def test_disabled_server_is_skipped(mcp_config):
    mcp_config.get("mcp_servers")["demo"]["disabled"] = True
    manager = MCPManager(mcp_config)
    try:
        assert manager.connect_all() == []
        assert not manager.errors
    finally:
        manager.shutdown()


def test_tools_register_into_the_agent_registry(mcp_config):
    from jarvis.tools import default_registry

    manager = MCPManager(mcp_config)
    try:
        registry = default_registry()
        for tool in manager.connect_all():
            registry.add(tool)
        assert "mcp__demo__echo" in registry.names()
        offered = {s["function"]["name"] for s in registry.specs()}
        assert "mcp__demo__echo" in offered
    finally:
        manager.shutdown()
