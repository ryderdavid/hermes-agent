"""MCP App views in a Desktop chat on the canonical wire (openspec mcp-apps-host, design M7; live check 2a.5).

A Desktop chat's turn runs on the session authority (``gateway.run`` platform ``local``) and its viewers attach
to the authority's event stream, so tui_gateway has no session record for it. The tool's ``ui://`` view must
still be stored as an ``mcp_app`` surface, sent to the chat's viewers, and served to them through
``ui.mcp.*`` with the same mediator. A tool call with no session anywhere says so in the log.

Real dispatch, SessionDB, store, FanoutTransport and mediator; the authority is a stand-in holding one live
session, and the MCP server is the local fixture in tests/ui_surfaces/mcp_app_fixture.py.
"""

import json
import logging
from types import SimpleNamespace
from unittest.mock import patch

from mcp import types
import pytest

from gateway import local_desktop_ui
from gateway.session_context import clear_session_vars, set_session_vars
from tests.tui_gateway.test_ui_mcp_apps import DESKTOP, RESULT
from tests.tui_gateway.test_ui_surfaces import _transport, gw  # noqa: F401 -- fixture
from tests.ui_surfaces.mcp_app_fixture import HTML, SERVER, connected
from tui_gateway import server
from tui_gateway.transport import FanoutTransport, bind_transport, reset_transport
from ui_surfaces import mcp_results
from ui_surfaces.store import conversation_id

LOGICAL, PHYSICAL, ROUTE = "local-abc123", "desk", "agent:main:local:dm:local-abc123"


class _Stream:
    """The slice of ``gateway.session_events.SessionEvents`` a surface publish uses."""

    def __init__(self):
        self.fanout = FanoutTransport()
        self.published = []

    def publish(self, session_id, payload, *, event_type="message.complete"):
        self.published.append((event_type, session_id, payload))
        return True


@pytest.fixture
def desk(gw, monkeypatch):  # noqa: F811 -- the imported fixture
    """*gw* plus a session authority holding the Desktop chat ``local-abc123`` (stored as ``desk``), its viewer
    connected as a desktop MCP App host, and the fixture server connected."""
    gw.db.create_session(PHYSICAL, source="local")
    monkeypatch.setattr(server, "_live_transports", set())
    monkeypatch.setitem(server._mcp_hosts_state, "desktop_attached", False)
    stream = _Stream()
    authority = SimpleNamespace(profile_id="fixture", db=gw.db, runner=None,
                                sessions={LOGICAL: SimpleNamespace(event_stream=stream)},
                                physical_target=lambda ref: PHYSICAL if ref.session_id == LOGICAL else ref.session_id)
    monkeypatch.setattr("gateway.run_api._ACTIVE_RUNNER", SimpleNamespace(session_authority=authority))
    viewer = _transport()
    stream.fanout.attach(viewer)
    gw.advertise(viewer, surfaces=DESKTOP)
    server._live_transports.add(viewer)
    gw.authority, gw.stream, gw.viewer = authority, stream, viewer
    with connected() as session, patch("tools.approval_prompt.request_elicitation_consent", lambda *a, **k: "accept"):
        gw.mcp = session
        yield gw


@pytest.fixture(autouse=True)
def _no_window_sinks(monkeypatch):
    """``local_desktop_ui.wire`` without the process-wide desktop_ui / process / connector hooks."""
    for name in ("_install_emitter", "_install_process_sinks", "_install_connection_hook"):
        monkeypatch.setattr(local_desktop_ui, name, lambda: None)


def _turn_offer(authority=None, *, agent=None, call_id="call_desk_1"):
    """One MCP result offered inside a gateway.run local turn: the turn's context vars as the runner binds them
    and, with *authority*, the turn wired as a local-viewer turn of the Desktop chat (``local_desktop_ui.wire``)."""
    from tools.approval_context import reset_current_observability_context, set_current_observability_context
    result = types.CallToolResult.model_validate(RESULT)
    text = "\n".join(block.text for block in result.content)
    token = None
    if authority is not None:
        turn = SimpleNamespace(_approval_owner=(authority, LOGICAL, 1), _publish_execution=lambda *a: True,
                               _ctx=SimpleNamespace(session_id=PHYSICAL, session_key=ROUTE))
        token = local_desktop_ui.wire(turn, agent or SimpleNamespace())
    tokens = set_session_vars(platform="local", session_key=ROUTE, session_id=PHYSICAL, chat_id=LOGICAL)
    ids = set_current_observability_context(tool_call_id=call_id)
    try:
        return mcp_results.offer(SERVER, "forecast", result.structured_content, text,
                                 arguments={"city": "Oslo"}, result=result)
    finally:
        reset_current_observability_context(ids)
        clear_session_vars(tokens)
        local_desktop_ui.release(token)
        local_desktop_ui._process_routes.pop(ROUTE, None)


def _desk_surfaces(gw):
    return gw.store.list_for(conversation_id(gw.db, PHYSICAL))


def _rpc(method, transport, **params):
    """A ``ui.mcp.*`` request from *transport*, run inline as the legacy fallback of the canonical socket does."""
    token = bind_transport(transport)
    try:
        return server.handle_request({"id": 1, "method": method, "params": {"session_id": LOGICAL, **params}})
    finally:
        reset_transport(token)


def test_a_tool_call_with_no_session_anywhere_logs_why(desk, caplog):
    with caplog.at_level(logging.INFO, logger="ui_surfaces"):
        assert _turn_offer() is None
    assert any("ui_surface mcp_app" in r.getMessage() and "reason=no_session" in r.getMessage()
               for r in caplog.records)
    assert _desk_surfaces(desk) == []


def test_a_desktop_chat_turn_stores_the_view_and_sends_it_to_the_chats_viewers(desk, caplog):
    with caplog.at_level(logging.INFO, logger="ui_surfaces"):
        note = _turn_offer(desk.authority)

    (surface,) = _desk_surfaces(desk)
    assert note is not None and surface.surface_id in note
    assert (surface.renderer, surface.status) == ("mcp_app", "ready")
    (event, sid, payload), = desk.stream.published
    assert (event, sid, payload["surface"]["surface_id"]) == ("ui.surface.snapshot", LOGICAL, surface.surface_id)
    assert HTML not in json.dumps(payload)
    assert desk.emitted == []  # nothing through tui_gateway's own emit: it has no such session
    stored = [r.getMessage() for r in caplog.records if "reason=stored" in r.getMessage()]
    assert len(stored) == 1 and f"session_id={LOGICAL}" in stored[0] and "viewers=1" in stored[0]


def test_a_local_model_turn_in_a_desktop_chat_stores_nothing(desk):
    local = SimpleNamespace(local=True)
    with patch("agent.inference_locality.agent_is_local", lambda agent: getattr(agent, "local", False)):
        assert _turn_offer(desk.authority, agent=local) is None
    assert _desk_surfaces(desk) == [] and desk.stream.published == []


def test_the_chats_viewer_reads_the_view_and_its_calls_go_through_the_mediator(desk):
    _turn_offer(desk.authority)
    (surface,) = _desk_surfaces(desk)

    resource = _rpc("ui.mcp.resource", desk.viewer, surface_id=surface.surface_id)
    assert resource["result"]["status"] == "ok" and resource["result"]["html"] == HTML

    called = _rpc("ui.mcp.call", desk.viewer, surface_id=surface.surface_id, request_id=7, name="refresh",
                  arguments={"city": "Bergen"})
    assert called["result"]["decision"] == "allowed" and called["result"]["reply"]["id"] == 7
    assert desk.mcp.calls == [("refresh", {"city": "Bergen"})]


def test_a_connection_that_does_not_view_the_chat_reads_nothing(desk):
    _turn_offer(desk.authority)
    (surface,) = _desk_surfaces(desk)

    refused = _rpc("ui.mcp.resource", _transport(), surface_id=surface.surface_id)
    assert refused["error"]["code"] == 4001


def test_wire_records_the_turns_owner_until_release():
    authority, agent = object(), SimpleNamespace()
    turn = SimpleNamespace(_approval_owner=(authority, LOGICAL, 3), _publish_execution=lambda *a: True,
                           _ctx=SimpleNamespace(session_id=PHYSICAL, session_key=ROUTE))
    token = local_desktop_ui.wire(turn, agent)
    tokens = set_session_vars(session_id=PHYSICAL)
    try:
        assert local_desktop_ui.turn_owner() == (authority, LOGICAL, agent)
        local_desktop_ui.release(token)
        assert local_desktop_ui.turn_owner() is None
    finally:
        clear_session_vars(tokens)
        local_desktop_ui._process_routes.pop(ROUTE, None)
