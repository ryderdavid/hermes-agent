"""A local fixture MCP App server for tests (openspec mcp-apps-host task 2.1): no process, no network.

``FixtureSession`` stands in for the SDK ``ClientSession`` of a connected server named ``weather``. Its tools
and results are real ``mcp.types`` models, so the gateway reads them exactly as it reads a live server's.
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

from mcp import types

SERVER = "weather"
URI = "ui://weather/forecast.html"
HTML = "<!doctype html><title>Forecast</title><p id=f></p>"
_TOOLS = [
    {"name": "forecast", "inputSchema": {"type": "object"}, "annotations": {"readOnlyHint": True},
     "_meta": {"ui": {"resourceUri": URI}}},
    {"name": "refresh", "inputSchema": {"type": "object"}, "annotations": {"readOnlyHint": True},
     "_meta": {"ui": {"visibility": ["app"]}}},
    {"name": "set_alert", "inputSchema": {"type": "object"},
     "annotations": {"readOnlyHint": False, "destructiveHint": False}, "_meta": {"ui": {"visibility": ["app"]}}},
    {"name": "delete_alerts", "inputSchema": {"type": "object"}, "_meta": {"ui": {"visibility": ["app"]}}},
    {"name": "model_only", "inputSchema": {"type": "object"}, "annotations": {"readOnlyHint": True},
     "_meta": {"ui": {"visibility": ["model"]}}},
    {"name": "admin_reset", "inputSchema": {"type": "object"}, "annotations": {"readOnlyHint": True}},
]


def tools() -> list[types.Tool]:
    return [types.Tool.model_validate(raw) for raw in _TOOLS]


class FixtureSession:
    """The server's side of the connection, recording what it was asked."""

    def __init__(self, html: str = HTML, mime: str = "text/html;profile=mcp-app") -> None:
        self.html, self.mime = html, mime
        self.calls: list = []
        self.reads: list = []

    async def call_tool(self, name, arguments=None, **_kw):
        self.calls.append((name, arguments))
        return types.CallToolResult.model_validate({
            "content": [{"type": "text", "text": f"{name}: Rain, 7°C"}],
            "structuredContent": {"tool": name, "temperature": 7}})

    async def read_resource(self, uri):
        self.reads.append(str(uri))
        return types.ReadResourceResult.model_validate({"contents": [{
            "uri": URI, "mimeType": self.mime, "text": self.html,
            "_meta": {"ui": {"csp": {"connectDomains": ["api.weather.example"]}}}}]})


def _run_inline(coro_or_factory, timeout=30):
    coro = coro_or_factory() if callable(coro_or_factory) else coro_or_factory
    loop = asyncio.new_event_loop()

    async def run():
        from tools import mcp_tool
        for server in list(mcp_tool._servers.values()):
            if getattr(server, "_rpc_lock", None) is None:
                server._rpc_lock = asyncio.Lock()
        return await coro
    try:
        return loop.run_until_complete(run())
    finally:
        loop.close()


@contextmanager
def connected(session: FixtureSession | None = None, *, trust: str = "full", connected: bool = True):
    """The fixture server connected under its name, with discovery's metadata recorded as for a live server.
    ``connected=False``: discovered, but the connection is gone."""
    from tools import mcp_tool
    from tools.mcp_tool_registration import _record_tool_trust_metadata
    session = session or FixtureSession()
    ledgers = ("_servers", "_server_trust_levels", "_tool_read_only_hints", "_tool_ui_meta",
               "_tool_destructive_hints", "_mcp_tool_server_names")
    saved = {name: dict(getattr(mcp_tool, name)) for name in ledgers}
    try:
        for name in ledgers:
            getattr(mcp_tool, name).clear()
        _record_tool_trust_metadata(SERVER, {"trust": trust}, tools(), SERVER)
        for tool in _TOOLS:
            mcp_tool._mcp_tool_server_names[f"mcp__{SERVER}__{tool['name']}"] = SERVER
        mcp_tool._mcp_tool_server_names["mcp__fastmail__send_email"] = "fastmail"
        mcp_tool._tool_read_only_hints["fastmail"] = {"send_email": False}
        if connected:
            mcp_tool._servers[SERVER] = SimpleNamespace(session=session, _rpc_lock=None, tool_timeout=30)
        with patch("tools.mcp_tool_loop._run_on_mcp_loop", side_effect=_run_inline):
            yield session
    finally:
        for name in ledgers:
            getattr(mcp_tool, name).clear()
            getattr(mcp_tool, name).update(saved[name])
