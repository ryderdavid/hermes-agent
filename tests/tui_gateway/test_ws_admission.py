"""Per-peer /api/ws admission (hermes-agent-7z9): one client's reconnect storm stays bounded.

On 2026-12-08 a phone opened 4300 gateway sockets in 15 minutes from one IP, held about 2800 of them
open, and the gateway hit EMFILE (``socket.accept() out of system resource``) for every client.
"""

import asyncio
import logging

import pytest

from tui_gateway import server
from tui_gateway import ws as ws_mod
from tui_gateway import ws_admission as adm
from tui_gateway.ws_admission import WSPeerAdmission, WSPeerLimits, admitted

PHONE = "100.70.101.118"
DESKTOP = "100.110.97.10"


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def _scope(host, port=40000):
    return {"type": "websocket", "path": "/api/ws", "client": (host, port)}


def test_defaults_match_config_defaults():
    from hermes_cli.config_defaults import DEFAULT_CONFIG

    assert adm.limits_from_config(DEFAULT_CONFIG) == WSPeerLimits()
    assert adm.limits_from_config({}) == WSPeerLimits()
    custom = adm.limits_from_config({"dashboard": {"ws_peer_limits": {
        "max_sockets": 0, "max_accepts": 5, "window_s": -1, "loopback_max_sockets": "x"}}})
    assert (custom.max_sockets, custom.max_accepts, custom.window_s, custom.loopback_max_sockets) == (
        0, 5, WSPeerLimits().window_s, WSPeerLimits().loopback_max_sockets)


def test_storm_from_one_peer_stays_bounded_and_another_peer_still_connects(caplog):
    """3000 connect/drop cycles at the incident's ~4/s, plus sockets the phone never closes."""
    clock = _Clock()
    limits = WSPeerLimits()  # the shipped defaults
    table = WSPeerAdmission(limits, clock=clock)
    held = []  # sockets the phone keeps open (it answered heartbeats on ~2800 of them)
    peak_open = 0
    accepted_per_window: dict[int, int] = {}
    desktop_refusals = 0
    caplog.set_level(logging.WARNING, logger=adm.__name__)
    for cycle in range(3000):
        clock.now += 0.25
        if table.admit(PHONE) is None:
            accepted_per_window[int((clock.now - 1000.0) // limits.window_s)] = (
                accepted_per_window.get(int((clock.now - 1000.0) // limits.window_s), 0) + 1)
            if cycle % 3 == 0:
                held.append(PHONE)  # leaked by the client
            else:
                table.release(PHONE)  # dropped ~0.2 s after accept
        peak_open = max(peak_open, table.open_sockets(PHONE))
        if cycle % 100 == 0:  # a well-behaved second client reconnects meanwhile
            if table.admit(DESKTOP) is None:
                table.release(DESKTOP)
            else:
                desktop_refusals += 1
    assert peak_open <= limits.max_sockets
    assert len(held) <= limits.max_sockets
    assert max(accepted_per_window.values()) <= limits.max_accepts
    assert desktop_refusals == 0
    assert table.tracked_peers() <= 2
    windows = (3000 * 0.25) / limits.window_s
    refusals = [r for r in caplog.records if "ws admission refused" in r.getMessage()]
    assert refusals, "the storm must be reported"
    assert len(refusals) <= windows + 1, "logged once per peer per window, not per socket"
    # The phone recovers once its sockets close and the window passes.
    for _ in held:
        table.release(PHONE)
    clock.now += limits.window_s
    assert table.admit(PHONE) is None


def _summaries(caplog):
    return [r.getMessage() for r in caplog.records if "ws admission refused" in r.getMessage()]


def test_every_window_with_refusals_gets_one_count_line_and_quiet_windows_none(caplog):
    """hermes-agent-m82.13: a count per window, including the last one, not one line per peer at best."""
    caplog.set_level(logging.WARNING, logger=adm.__name__)
    clock = _Clock()
    table = WSPeerAdmission(WSPeerLimits(max_sockets=1, max_accepts=0, window_s=10), clock=clock)
    assert table.admit(PHONE) is None  # the one allowed socket stays open
    for _ in range(5):
        assert table.admit(PHONE) == "too_many_sockets"
    assert table.admit(DESKTOP) is None
    assert table.admit(DESKTOP) == "too_many_sockets"
    assert _summaries(caplog) == [], "written when the window ends, not per refusal"
    clock.now += 10
    assert table.flush_refusals()
    clock.now += 25  # two quiet windows
    assert not table.flush_refusals()
    for _ in range(3):
        assert table.admit(PHONE) == "too_many_sockets"
    clock.now += 10
    assert table.admit(PHONE) == "too_many_sockets"  # a later refusal closes the old window itself
    clock.now += 10
    assert table.flush_refusals()
    lines = _summaries(caplog)
    assert len(lines) == 3
    assert "refused 6 sockets" in lines[0] and "peers=2" in lines[0]
    assert f"{PHONE}:5(open=1)" in lines[0] and f"{DESKTOP}:1(open=1)" in lines[0]
    assert "too_many_sockets:6" in lines[0]
    assert "refused 3 sockets" in lines[1] and "refused 1 sockets" in lines[2]


def test_refusal_window_schedules_its_own_flush():
    """The trailing window is written even when no later socket arrives to close it."""
    clock = _Clock()
    scheduled = []
    table = WSPeerAdmission(WSPeerLimits(max_sockets=0, max_accepts=1, window_s=10), clock=clock,
                            flush_timer=lambda delay, fn: scheduled.append((delay, fn)))
    assert table.admit(PHONE) is None
    for _ in range(50):
        assert table.admit(PHONE) == "accept_rate"
    assert len(scheduled) == 1, "one timer per window, not per refusal"
    delay, fn = scheduled[0]
    assert delay >= 10
    clock.now += delay
    assert fn() is True
    assert not table.flush_refusals(force=True)


def test_concurrent_cap_refuses_new_sockets_until_one_closes():
    clock = _Clock()
    table = WSPeerAdmission(WSPeerLimits(max_sockets=3, max_accepts=0), clock=clock)
    assert [table.admit(PHONE) for _ in range(5)] == [None, None, None, "too_many_sockets", "too_many_sockets"]
    table.release(PHONE)
    assert table.admit(PHONE) is None


def test_accept_rate_resets_with_the_window():
    clock = _Clock()
    table = WSPeerAdmission(WSPeerLimits(max_sockets=0, max_accepts=2, window_s=10), clock=clock)
    for _ in range(2):
        assert table.admit(PHONE) is None
        table.release(PHONE)
    assert table.admit(PHONE) == "accept_rate"
    clock.now += 10
    assert table.admit(PHONE) is None


def test_loopback_and_socketless_peers_use_the_loopback_limits():
    table = WSPeerAdmission(WSPeerLimits(max_sockets=1, max_accepts=1, loopback_max_sockets=3,
                                         loopback_max_accepts=0), clock=_Clock())
    for host in ("127.0.0.1", "::1", "testclient", None):
        assert [table.admit(host) for _ in range(4)][-1] == "too_many_sockets", host
    assert table.admit(PHONE) is None
    assert table.admit(PHONE) is not None


def test_idle_peers_are_pruned_so_the_table_stays_bounded():
    clock = _Clock()
    table = WSPeerAdmission(WSPeerLimits(), clock=clock)
    for i in range(3000):
        host = f"100.64.{i // 250}.{i % 250}"
        assert table.admit(host) is None
        table.release(host)
        clock.now += 0.01
    clock.now += 10
    table.admit("100.99.0.1")
    assert table.tracked_peers() <= adm._PRUNE_AT + 1


def test_admitted_counts_once_releases_on_error_and_skips_nested_guards():
    adm.reset_admission(WSPeerLimits(max_sockets=1, max_accepts=0))
    scope = _scope(PHONE)
    with admitted(scope) as ok:
        assert ok
        with admitted(scope) as inner:  # the dashboard route under the gateway listener
            assert inner
        assert adm.admission().open_sockets(PHONE) == 1
        with admitted(_scope(PHONE, 40001)) as second:
            assert not second
    assert adm.admission().open_sockets(PHONE) == 0
    with pytest.raises(RuntimeError):
        with admitted(_scope(PHONE)) as ok:
            assert ok
            raise RuntimeError("handler crashed")
    assert adm.admission().open_sockets(PHONE) == 0


def test_handle_ws_dropped_before_ready_releases_everything_without_pool_work(monkeypatch):
    """A client that closes before ``gateway.ready`` leaves no transport, task or queued thread work."""
    teardown_calls = []
    monkeypatch.setattr(server, "_close_sessions_for_transport",
                        lambda transport, **kw: teardown_calls.append(transport) or (0, 0))
    monkeypatch.setattr(server, "_release_wake_for_transport",
                        lambda transport: teardown_calls.append(transport) or False)
    monkeypatch.setattr(server, "resolve_skin", dict)
    server._live_transports.clear()

    class DropsAtReady:
        closed = 0

        async def accept(self):
            pass

        async def send_text(self, line):
            raise ws_mod._WebSocketDisconnect()

        async def receive_text(self):  # pragma: no cover - never reached
            raise AssertionError("read loop must not start")

        async def close(self):
            DropsAtReady.closed += 1

    async def storm():
        before = len(asyncio.all_tasks())
        for _ in range(200):
            await ws_mod.handle_ws(DropsAtReady())
        await asyncio.sleep(0)
        return len(asyncio.all_tasks()) - before

    leftover_tasks = asyncio.run(storm())
    assert DropsAtReady.closed == 200
    assert not server._live_transports
    assert leftover_tasks <= 0
    assert teardown_calls == []


def test_dashboard_route_refuses_a_peer_over_its_cap_before_the_auth_gate():
    """A standalone dashboard (no gateway listener in front) applies the same guard on its own route."""
    from starlette.testclient import TestClient
    from starlette.websockets import WebSocketDisconnect

    from hermes_cli import web_server

    adm.reset_admission(WSPeerLimits(loopback_max_sockets=1))
    assert adm.admission().admit("testclient") is None  # the peer's one allowed socket, still open
    client = TestClient(web_server.app)
    with pytest.raises(WebSocketDisconnect) as refused:
        with client.websocket_connect("/api/ws"):
            pass
    assert refused.value.code == adm.REFUSED_CLOSE_CODE
    adm.admission().release("testclient")
    with pytest.raises(WebSocketDisconnect) as gated:  # admitted now: the auth gate answers instead
        with client.websocket_connect("/api/ws"):
            pass
    assert gated.value.code != adm.REFUSED_CLOSE_CODE
    assert adm.admission().open_sockets("testclient") == 0
