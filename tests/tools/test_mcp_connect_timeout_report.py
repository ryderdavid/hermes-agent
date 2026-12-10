"""A stdio MCP server that misses ``connect_timeout`` must be reported as a timeout (hermes-agent-d4y).

The live gateway logged ``Failed to connect to MCP server 'ynab' (command=uv): CancelledError`` when
``uv tool run mcp-ynab`` took longer than its 30 s ``connect_timeout`` under heavy load. ``start()``
cancels the run task when the connect timeout fires; ``shutdown()`` then awaited that cancelled task,
re-raised its ``CancelledError`` over the ``TimeoutError`` and skipped the rest of its teardown.
"""

import asyncio
import sys
import textwrap

import pytest

import tools.mcp_tool as mcp_mod
from tools import mcp_tool_discovery as _mcp_discovery


@pytest.fixture(autouse=True)
def _reset_mcp_state():
    snapshot = (dict(mcp_mod._servers), set(mcp_mod._server_connecting), dict(mcp_mod._server_connect_errors),
                dict(mcp_mod._server_connect_retry_after), dict(mcp_mod._server_connect_failures))
    mcp_mod._servers.clear()
    mcp_mod._server_connecting.clear()
    mcp_mod._server_connect_errors.clear()
    mcp_mod._server_connect_retry_after.clear()
    mcp_mod._server_connect_failures.clear()
    try:
        yield
    finally:
        servers, connecting, errs, retry_after, failures = snapshot
        mcp_mod._servers.clear(); mcp_mod._servers.update(servers)
        mcp_mod._server_connecting.clear(); mcp_mod._server_connecting.update(connecting)
        mcp_mod._server_connect_errors.clear(); mcp_mod._server_connect_errors.update(errs)
        mcp_mod._server_connect_retry_after.clear(); mcp_mod._server_connect_retry_after.update(retry_after)
        mcp_mod._server_connect_failures.clear(); mcp_mod._server_connect_failures.update(failures)


@pytest.mark.skipif(not mcp_mod._MCP_AVAILABLE, reason="mcp SDK not installed")
def test_slow_stdio_server_is_reported_as_connect_timeout(tmp_path):
    """A real stdio child that never answers the handshake (like a cold ``uv tool run`` under load)."""
    slow = tmp_path / "slow_server.py"
    slow.write_text(textwrap.dedent("""
        import time
        time.sleep(30)
    """))
    cfg = {"command": sys.executable, "args": [str(slow)], "connect_timeout": 1}
    mcp_mod._server_connecting.add("slow")

    asyncio.run(asyncio.wait_for(_mcp_discovery._discover_all({"slow": cfg}), timeout=20))

    message = mcp_mod._server_connect_errors.get("slow")
    assert message == "no MCP handshake within connect_timeout=1s"
    assert "slow" not in mcp_mod._servers


def _hanging_server(monkeypatch):
    async def hang(self, config):
        await asyncio.Event().wait()

    monkeypatch.setattr(mcp_mod.MCPServerTask, "run", hang)
    server = mcp_mod.MCPServerTask("hang")
    server._registered_tool_names = ["mcp__hang__t"]
    return server


def test_shutdown_after_connect_timeout_finishes_teardown(monkeypatch):
    server = _hanging_server(monkeypatch)
    deregistered = []
    monkeypatch.setattr(mcp_mod.MCPServerTask, "_deregister_tools",
                        lambda self: deregistered.append(self.name))

    async def scenario():
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(server.start({}), timeout=0.05)
        await server.shutdown()  # used to raise the run task's CancelledError here

    asyncio.run(scenario())
    assert deregistered == ["hang"]
    assert server._task.cancelled()


def test_shutdown_still_propagates_a_cancel_aimed_at_its_caller(monkeypatch):
    server = _hanging_server(monkeypatch)

    async def scenario():
        server._task = asyncio.ensure_future(server.run({}))
        closer = asyncio.ensure_future(server.shutdown())
        await asyncio.sleep(0.01)
        closer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await closer
        server._task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await server._task

    asyncio.run(scenario())
