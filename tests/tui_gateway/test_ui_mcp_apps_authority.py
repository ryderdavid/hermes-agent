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
from tests.tui_gateway.test_ui_surfaces import _transport, gw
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
def desk(gw, monkeypatch):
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


# ── what a view asks of a Desktop chat on the session authority ───────────────────────────────

class _Owner:
    """The Desktop chat's owner at its approval card: answers each ``approval`` server request with *choice*
    (``None``: never answers)."""

    def __init__(self, choice="once"):
        self.choice, self.asked = choice, []

    def write(self, frame) -> bool:
        if frame.get("method") == "approval":
            self.asked.append(frame["params"])
            if self.choice is not None:
                from gateway import session_server_requests
                session_server_requests.resolve({"jsonrpc": "2.0", "id": frame["id"], "result": {"choice": self.choice}})
        return True


@pytest.fixture
def chat(desk, monkeypatch):
    """*desk* with the session authority's slice a view's ``ui/message`` and approval need: the chat's route and
    attached viewer (its actor), the gateway loop running, and an admission that records what it is given. The
    sidecar's own paths (``prompt.submit``, ``request_elicitation_consent``) record any use: none is expected."""
    import asyncio
    import threading

    from tools.approval import clear_session
    live = desk.authority.sessions[LOGICAL]
    live.route, desk.actor = ROUTE, SimpleNamespace(subject="owner", transport_id="desk-viewer")
    live.subscribers = {"sub-1": desk.actor}
    desk.authority.events = {"desk-viewer": desk.viewer}
    desk.submitted, desk.refusal, desk.sidecar = [], None, []

    async def submit(actor, request):
        if desk.refusal is not None:
            raise desk.refusal
        desk.submitted.append((actor, request))
        return SimpleNamespace(status="queued")

    desk.authority.submit = submit
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    desk.authority.runner = SimpleNamespace(_gateway_loop=loop)
    desk.owner = _Owner()
    monkeypatch.setattr(desk.viewer, "write", lambda frame: desk.viewer.frames.append(frame) or desk.owner.write(frame),
                        raising=False)
    monkeypatch.setitem(server._methods, "prompt.submit", lambda rid, params: desk.sidecar.append(params) or {})
    monkeypatch.setattr("tools.approval_prompt.request_elicitation_consent",
                        lambda *a, **k: desk.sidecar.append(a) or "accept")
    try:
        yield desk
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(timeout=5)
        loop.close()
        clear_session(ROUTE)


def _view(chat):
    _turn_offer(chat.authority)
    (surface,) = _desk_surfaces(chat)
    return surface


def _ui_message(chat, surface, text, age):
    return _rpc("ui.mcp.message", chat.viewer, surface_id=surface.surface_id, gesture_age_ms=age, message={
        "jsonrpc": "2.0", "id": 1, "method": "ui/message",
        "params": {"role": "user", "content": [{"type": "text", "text": text}]}})["result"]


def test_a_message_right_after_a_gesture_becomes_a_hidden_turn_of_the_chat(chat):
    from gateway.session_display import admit_display
    surface = _view(chat)
    late = _ui_message(chat, surface, "Alert me at 5", 5001)
    assert (late["decision"], late["reason"]) == ("refused", "no_gesture") and chat.submitted == []

    got = _ui_message(chat, surface, "Alert me at 5", 800)

    assert got["decision"] == "allowed" and got["reply"] == {"jsonrpc": "2.0", "id": 1, "result": {}}
    ((actor, request),) = chat.submitted
    assert actor is chat.actor  # the viewer that forwarded it, a subscriber of this chat
    assert (request.ref.session_id, request.intent) == (LOGICAL, "queue")
    assert admit_display(request.payload) == {"display_v1": {"kind": "hidden"}}
    text = request.payload["text"]
    assert text.startswith("[app message · weather]\n") and '"Alert me at 5"' in text and "Untrusted input" in text
    assert chat.sidecar == []


def test_a_reference_in_a_view_message_is_never_expanded(chat):
    from agent.context_references import REFERENCE_PATTERN
    surface = _view(chat)
    assert _ui_message(chat, surface, "see @file:/etc/hosts and @diff", 300)["decision"] == "allowed"
    ((_actor, request),) = chat.submitted
    text = request.payload["text"]
    assert "@" not in text and not REFERENCE_PATTERN.search(text)
    line = next(row for row in text.splitlines() if row.startswith("text: "))
    assert json.loads(line[len("text: "):]) == "see @file:/etc/hosts and @diff"  # the same JSON string


def test_a_message_the_chat_does_not_take_is_reported_not_delivered(chat):
    from hermes_state_runtime import RuntimeStoreError
    surface = _view(chat)
    chat.refusal = RuntimeStoreError("runtime_draining")
    got = _ui_message(chat, surface, "Alert me at 5", 300)
    assert (got["decision"], got["reason"]) == ("refused", "not_delivered") and chat.sidecar == []


def _view_call(chat, surface, name, request_id=1):
    return _rpc("ui.mcp.call", chat.viewer, surface_id=surface.surface_id, request_id=request_id, name=name)["result"]


def test_a_views_write_is_asked_on_the_chats_approval_card_and_an_approval_runs_it(chat, monkeypatch):
    from tools import mcp_tool
    monkeypatch.setitem(mcp_tool._server_trust_levels, SERVER, "untrusted")
    surface = _view(chat)

    got = _view_call(chat, surface, "set_alert")

    assert (got["decision"], got["reason"]) == ("approved", "trust_policy")
    (asked,) = chat.owner.asked
    assert asked["session_id"] == LOGICAL and asked["command"] == "weather's view wants to run set_alert."
    assert asked["choices"] == ["once", "session", "always", "deny"] and asked["allow_permanent"] is True
    assert chat.mcp.calls == [("set_alert", {})] and chat.sidecar == []


def test_a_denied_write_returns_the_refusal_and_never_runs(chat, monkeypatch):
    from tools import mcp_tool
    monkeypatch.setitem(mcp_tool._server_trust_levels, SERVER, "untrusted")
    surface = _view(chat)
    chat.owner.choice = "deny"

    got = _view_call(chat, surface, "set_alert")

    assert (got["decision"], got["reason"]) == ("denied", "trust_policy")
    assert got["reply"]["error"]["data"]["reason"] == "denied" and chat.mcp.calls == []


def test_an_unanswered_ask_is_a_deny(chat, monkeypatch):
    from tools import mcp_tool
    monkeypatch.setitem(mcp_tool._server_trust_levels, SERVER, "untrusted")
    monkeypatch.setattr("tools.approval_context._get_approval_timeout", lambda: 0.5)
    surface = _view(chat)
    chat.owner.choice = None
    assert _view_call(chat, surface, "set_alert")["decision"] == "denied" and chat.mcp.calls == []


def test_allow_for_the_session_covers_the_chat_and_is_kept_under_its_route(chat, monkeypatch):
    from tools import mcp_tool
    from tools.approval import is_approved
    monkeypatch.setitem(mcp_tool._server_trust_levels, SERVER, "untrusted")
    surface = _view(chat)
    chat.owner.choice = "session"

    assert _view_call(chat, surface, "set_alert", 1)["decision"] == "approved"
    again = _view_call(chat, surface, "set_alert", 2)

    assert again["decision"] == "allowed" and len(chat.owner.asked) == 1 and len(chat.mcp.calls) == 2
    assert is_approved(ROUTE, "mcp:weather/set_alert")  # the key the chat's own turns read


def test_a_destructive_call_is_held_for_the_owner_every_time(chat):
    surface = _view(chat)
    chat.owner.choice = "always"  # a broader answer than offered covers this call only
    for request_id in (1, 2):
        assert _view_call(chat, surface, "delete_alerts", request_id)["decision"] == "approved"
    chat.owner.choice = "deny"
    held = _view_call(chat, surface, "delete_alerts", 3)

    assert (held["decision"], held["reason"]) == ("denied", "destructive")
    assert len(chat.owner.asked) == 3 and len(chat.mcp.calls) == 2
    assert all(asked["choices"] == ["once", "deny"] and asked["allow_permanent"] is False
               for asked in chat.owner.asked)
