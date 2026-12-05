"""Tests for the CRONOMETER_MCP_TOOLS allow-list.

A hosted server may need to expose only part of the tool surface, for example
read and logging tools but no deletes. The allow-list unregisters every other
tool at startup; unknown names fail the start instead of being ignored, so a
typo can't silently hide a tool or leave one exposed.
"""

from __future__ import annotations

import asyncio

import pytest
from mcp.server.mcpserver import MCPServer

from cronometer_api_mcp import server


def _make_server() -> MCPServer:
    """A fresh server, so tests never mutate the module-level `mcp`."""
    srv = MCPServer("test")

    @srv.tool()
    def get_food_log() -> str:
        """Read."""
        return "log"

    @srv.tool()
    def add_food_entry() -> str:
        """Write."""
        return "added"

    @srv.tool()
    def delete_recipe() -> str:
        """Delete."""
        return "deleted"

    return srv


def _tool_names(srv: MCPServer) -> set[str]:
    return {tool.name for tool in asyncio.run(srv.list_tools())}


@pytest.mark.parametrize("raw", [None, "", " "])
def test_unset_or_empty_keeps_all_tools(raw):
    srv = _make_server()

    server._apply_tool_allowlist(srv, raw)

    assert _tool_names(srv) == {"get_food_log", "add_food_entry", "delete_recipe"}


def test_allowlist_removes_unlisted_tools():
    srv = _make_server()

    server._apply_tool_allowlist(srv, " get_food_log, add_food_entry ,")

    assert _tool_names(srv) == {"get_food_log", "add_food_entry"}


def test_removed_tool_cannot_be_called():
    """Hidden from tools/list is not enough; the call path must reject it too."""
    srv = _make_server()

    server._apply_tool_allowlist(srv, "get_food_log")

    with pytest.raises(Exception, match="delete_recipe"):
        asyncio.run(srv.call_tool("delete_recipe", {}))


def test_unknown_names_raise_and_remove_nothing():
    srv = _make_server()

    with pytest.raises(ValueError) as exc_info:
        server._apply_tool_allowlist(srv, "get_food_log,nope,also_nope")

    message = str(exc_info.value)
    assert "CRONOMETER_MCP_TOOLS" in message
    assert "also_nope, nope" in message
    assert "get_food_log" not in message
    assert _tool_names(srv) == {"get_food_log", "add_food_entry", "delete_recipe"}


@pytest.mark.parametrize(
    ("raw", "error"),
    [
        ("get_food_log,typo_tool", "typo_tool"),
        (",", "contains no tool names"),
        (" , , ", "contains no tool names"),
    ],
)
def test_main_exits_on_invalid_allowlist(monkeypatch, caplog, raw, error):
    srv = _make_server()
    monkeypatch.setattr(server, "mcp", srv)
    monkeypatch.setenv("CRONOMETER_MCP_TOOLS", raw)
    monkeypatch.setattr(srv, "run", lambda **_: pytest.fail("server must not start"))

    with pytest.raises(SystemExit) as exc_info:
        server.main()

    assert exc_info.value.code == 1
    assert "CRONOMETER_MCP_TOOLS" in caplog.text
    assert error in caplog.text


def test_main_applies_allowlist_before_serving(monkeypatch):
    srv = _make_server()
    monkeypatch.setattr(server, "mcp", srv)
    monkeypatch.setenv("CRONOMETER_MCP_TOOLS", "get_food_log")
    served = []
    monkeypatch.setattr(srv, "run", lambda **_: served.append(_tool_names(srv)))

    server.main()

    assert served == [{"get_food_log"}]
