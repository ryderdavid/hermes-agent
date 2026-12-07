"""The restart race on the API server port (2026-12-06): a deploy that restarted the gateway
seconds after another restart found 8642 still held, gave up after ~2 s, parked api_server as
non-retryable and failed its 8-minute health check. Now the bind waits, a conflict stays
retryable for a window, and the error names the holder (gateway/platforms/api_server_bind.py)."""

import asyncio
import shutil
import socket

import pytest

from gateway.config import PlatformConfig
from gateway.platforms import api_server_bind
from gateway.platforms.api_server import APIServerAdapter

_KEY = "sk-test-strong-key-0123456789"


def _adapter(port):
    return APIServerAdapter(PlatformConfig(enabled=True, extra={"host": "127.0.0.1", "port": port, "key": _KEY}))


def _hold(port=0):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", port))
    s.listen(1)
    return s


@pytest.fixture(autouse=True)
def _forget_conflicts():
    api_server_bind._first_conflict.clear()
    yield
    api_server_bind._first_conflict.clear()


@pytest.mark.asyncio
async def test_startup_waits_for_a_predecessor_that_releases_the_port(monkeypatch):
    monkeypatch.setattr(api_server_bind, "BIND_WAIT_SECONDS", 10.0)
    holder = _hold()
    port = holder.getsockname()[1]
    asyncio.get_running_loop().call_later(1.0, holder.close)
    adapter = _adapter(port)
    try:
        assert await adapter.connect() is True
        assert adapter.has_fatal_error is False
        assert port not in api_server_bind._first_conflict
    finally:
        await adapter.disconnect()


@pytest.mark.asyncio
async def test_a_conflict_inside_the_window_is_retryable_and_names_the_holder(monkeypatch):
    monkeypatch.setattr(api_server_bind, "BIND_WAIT_SECONDS", 0.3)
    holder = _hold()
    port = holder.getsockname()[1]
    adapter = _adapter(port)
    try:
        assert await adapter.connect() is False
        assert adapter.fatal_error_code == "api_server_port_in_use"
        assert adapter.fatal_error_retryable is True
        assert "retrying for up to 10 minutes" in adapter.fatal_error_message
        if shutil.which("lsof"):
            assert "pid " in adapter.fatal_error_message
    finally:
        holder.close()
        await adapter.disconnect()


@pytest.mark.asyncio
async def test_the_watchers_next_attempt_binds_once_the_port_frees(monkeypatch):
    monkeypatch.setattr(api_server_bind, "BIND_WAIT_SECONDS", 0.3)
    holder = _hold()
    port = holder.getsockname()[1]
    first = _adapter(port)
    assert await first.connect() is False and first.fatal_error_retryable is True
    await first.disconnect()
    holder.close()
    second = _adapter(port)  # what the reconnect watcher builds on its next pass
    try:
        assert await second.connect() is True
        assert port not in api_server_bind._first_conflict
    finally:
        await second.disconnect()


def test_the_window_closes_after_the_first_sighting(monkeypatch):
    monkeypatch.setattr(api_server_bind, "CONFLICT_RETRY_WINDOW_SECONDS", 600.0)
    assert api_server_bind.conflict_is_retryable(9, now=100.0) is True
    assert api_server_bind.conflict_is_retryable(9, now=699.0) is True
    assert api_server_bind.conflict_is_retryable(9, now=700.0) is False
    api_server_bind.clear_conflict(9)
    assert api_server_bind.conflict_is_retryable(9, now=5000.0) is True


def test_bind_delay_backs_off_and_caps():
    assert [api_server_bind.bind_delay(n) for n in (0, 1, 3, 20)] == [0.25, 0.5, 1.0, 2.0]


def test_port_holders_of_a_free_port_is_empty():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    assert api_server_bind.port_holders(port) == ""
