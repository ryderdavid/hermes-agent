"""MCP App views through the gateway (openspec mcp-apps-host tasks 2.1 to 2.4 and 2a.6; docs/ui-surfaces.md §14).

Real dispatch, SessionDB, store and mediator; the MCP server is the local fixture in
tests/ui_surfaces/mcp_app_fixture.py (no process, no network) and the owner's approval answer is patched.
"""

import json
import logging
from unittest.mock import patch

from mcp import types
import pytest

from hermes_state import SessionDB
from tests.tui_gateway.test_ui_surfaces import _record, _transport, gw
from tests.ui_surfaces.mcp_app_fixture import HTML, SERVER, URI, FixtureSession, connected
from tests.ui_surfaces.test_mcp_apps_mediator import FakePorts
from tui_gateway import server
from ui_surfaces import a2ui, mcp_results, runtime, selection
from ui_surfaces.mcp_apps import record
from ui_surfaces.mcp_apps.mediator import Mediator, View
from ui_surfaces.store import SurfaceStore, conversation_id

HOST = {"schema": 1, "renderers": {"mcp_app": {"versions": ["1"]}}}
DESKTOP = {**HOST, "capabilities": ["ui.mcp.desktop_host"]}
RESULT = {"content": [{"type": "text", "text": "Oslo: rain, 7°C"}], "structuredContent": {"city": "Oslo", "c": 7}}


@pytest.fixture
def app(gw, monkeypatch):
    """*gw* with the fixture server connected, no desktop host anywhere, and the owner answering *answer*."""
    monkeypatch.setattr(server, "_live_transports", set())
    monkeypatch.setitem(server._mcp_hosts_state, "desktop_attached", False)
    gw.asked = []
    gw.answer = "accept"

    def consent(message, description, **kw):
        gw.asked.append((message, kw.get("title"), kw.get("remember_key")))
        return gw.answer
    with connected() as session, patch("tools.approval_prompt.request_elicitation_consent", consent):
        gw.mcp = session
        yield gw


def _offer(gw, *, tool="forecast", arguments=None, result=None, session_id="ui-1", call_id="call_app_1"):
    """One MCP result offered inside a turn of *session_id*, as the MCP handler does after the call."""
    from tools.approval_context import reset_current_observability_context, set_current_observability_context
    result = types.CallToolResult.model_validate(result or RESULT)
    text = "\n".join(block.text for block in result.content)
    tokens = server._set_session_context(gw.sessions[session_id]["session_key"], ui_session_id=session_id)
    ids = set_current_observability_context(tool_call_id=call_id)
    try:
        return mcp_results.offer(SERVER, tool, result.structured_content, text,
                                 arguments=arguments if arguments is not None else {"city": "Oslo"}, result=result)
    finally:
        reset_current_observability_context(ids)
        server._clear_session_context(tokens)


def _surfaces(gw, key="chat"):
    return gw.store.list_for(conversation_id(gw.db, key))


def _stored(gw):
    gw.advertise(surfaces=HOST)
    assert _offer(gw) is not None
    (surface,) = _surfaces(gw)
    gw.emitted.clear()
    return surface


def _call(gw, method, **params):
    """A long handler, run inline (``dispatch`` would hand it to the pool)."""
    return server.handle_request({"id": 1, "method": method, "params": {"session_id": "ui-1", **params}})


# ── rung 2: the stored surface ────────────────────────────────────────────────────────────────

def test_the_gateway_installs_its_half():
    assert runtime.mcp_app_publisher() == server._mcp_app_publish


def test_a_tool_with_a_view_is_stored_as_a_replayable_app_surface(app):
    app.advertise(surfaces=HOST)

    note = _offer(app)

    (surface,) = _surfaces(app)
    assert note == record.note_for_model(surface) and surface.surface_id in note
    assert (surface.renderer, surface.renderer_version, surface.catalog_id) == ("mcp_app", "1", None)
    assert surface.payload == {
        "source": {"kind": "mcp", "server": SERVER, "label": SERVER, "tool": "forecast", "via": "app"},
        "server": SERVER, "tool": "forecast", "resource_uri": URI, "content_hash": None,
        "tool_input": {"city": "Oslo"}, "tool_result": {**RESULT, "isError": False, "resultType": "complete"},
        "model_context": None, "display_mode": "inline"}
    assert surface.fallback_text == "Oslo: rain, 7°C" and surface.title == "weather · forecast"
    (event, sid, payload), = app.emitted
    assert (event, sid, payload["surface"]["surface_id"]) == ("ui.surface.snapshot", "ui-1", surface.surface_id)
    assert HTML not in json.dumps(payload)  # never DOM state, never the document


def test_a_phone_opted_in_for_another_server_gets_no_app(app):
    app.advertise(surfaces={"schema": 1, "renderers": {"mcp_app": {"versions": ["1"], "servers": ["fastmail"]}}})
    assert _offer(app) is None and _surfaces(app) == []
    app.advertise(surfaces={"schema": 1, "renderers": {"mcp_app": {"versions": ["1"], "servers": [SERVER]}}})
    assert _offer(app, call_id="call_app_2") is not None


def test_no_host_anywhere_stores_nothing(app):
    app.advertise(surfaces={"schema": 1, "renderers": {"a2ui": {"versions": ["1.0"],
                                                                "catalogs": [a2ui.HERMES_CATALOG_ID]}}})
    assert _offer(app) is None and _surfaces(app) == [] and app.emitted == []


def test_a_desktop_host_elsewhere_is_enough_for_open_on_the_mac(app):
    desk = _transport()
    app.advertise(desk, surfaces=DESKTOP)
    server._live_transports.add(desk)
    assert _offer(app) is not None and _surfaces(app)[0].renderer == "mcp_app"


def test_a_local_model_turn_stores_nothing(app):
    from types import SimpleNamespace
    app.advertise(surfaces=HOST)
    app.sessions["ui-1"]["agent"] = SimpleNamespace(provider="lmstudio", base_url="http://127.0.0.1:1234/v1",
                                                    requested_provider="lmstudio")
    assert _offer(app) is None and _surfaces(app) == []


def test_a_tool_without_a_view_resource_stays_text(app):
    app.advertise(surfaces=HOST)
    assert _offer(app, tool="refresh") is None and _offer(app, tool="admin_reset") is None


def test_a_record_too_large_for_the_viewer_stays_text(app):
    app.advertise(surfaces={**HOST, "max_payload_bytes": 2048})
    assert _offer(app, arguments={"blob": "x" * 4096}) is None and _surfaces(app) == []


def test_rung_1_wins_over_rung_2(app):
    from tests.ui_surfaces.conftest import load
    case = load("mcp/server_a2ui.json")
    app.advertise(surfaces={"schema": 1, "renderers": {"mcp_app": {"versions": ["1"]},
                                                        "a2ui": {"versions": ["1.0"],
                                                                 "catalogs": [a2ui.HERMES_CATALOG_ID]}}})
    _offer(app, result={"content": case["result"]["content"], "structuredContent": case["result"]["structuredContent"]})
    (surface,) = _surfaces(app)
    assert surface.renderer == "a2ui"


# ── ui.mcp.resource ───────────────────────────────────────────────────────────────────────────

def test_the_declared_resource_is_read_and_its_hash_kept(app):
    surface = _stored(app)

    got = _call(app, "ui.mcp.resource", surface_id=surface.surface_id)["result"]

    assert got["status"] == "ok" and got["html"] == HTML and got["uri"] == URI
    assert got["csp"]["connectDomains"] == ["api.weather.example"] and app.mcp.reads == [URI]
    assert app.store.get(surface.conversation_id, surface.surface_id).payload["content_hash"] == got["content_hash"]
    assert _call(app, "ui.mcp.resource", surface_id=surface.surface_id)["result"]["status"] == "ok"


def test_another_address_is_never_fetched(app):
    surface = _stored(app)
    for uri in ("ui://weather/other.html", "https://evil.example/app.html"):
        got = _call(app, "ui.mcp.resource", surface_id=surface.surface_id, uri=uri)
        assert got["error"]["code"] == 4003 and got["error"]["data"]["reason"] == "not_declared"
    assert app.mcp.reads == []


def test_only_this_sessions_app_surfaces(app):
    surface = _stored(app)
    other = _call(app, "ui.mcp.resource", surface_id=surface.surface_id)
    assert "result" in other
    foreign = server.handle_request({"id": 1, "method": "ui.mcp.resource",
                                     "params": {"session_id": "ui-2", "surface_id": surface.surface_id}})
    assert foreign["error"]["code"] == 4004 and foreign["error"]["data"]["reason"] == "unknown_surface"
    card = app.render(tool_call_id="call_card")
    got = _call(app, "ui.mcp.resource", surface_id=card["surface_id"])
    assert got["error"]["data"]["reason"] == "unknown_surface"


def test_an_unsupported_document_degrades_to_the_text(app):
    surface = _stored(app)
    app.mcp.mime = "text/html"
    got = _call(app, "ui.mcp.resource", surface_id=surface.surface_id)["result"]
    assert (got["status"], got["reason"]) == ("unsupported", "unsupported_type")
    assert got["fallback_text"] == "Oslo: rain, 7°C" and "html" not in got and got["note"]


def test_a_disconnected_server_shows_the_stored_text(app):
    from tools import mcp_tool
    surface = _stored(app)
    mcp_tool._servers.pop(SERVER)
    got = _call(app, "ui.mcp.resource", surface_id=surface.surface_id)
    assert got["result"]["status"] == "unavailable" and got["result"]["fallback_text"] == "Oslo: rain, 7°C"


# ── ui.mcp.message: one mediator, whichever host ──────────────────────────────────────────────

MESSAGES = [
    ({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "refresh"}}, None),
    ({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "send_email"}}, None),
    ({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "delete_alerts"}}, None),
    ({"jsonrpc": "2.0", "id": 4, "method": "ui/message",
      "params": {"role": "user", "content": [{"type": "text", "text": "hi"}]}}, 9000),
    ({"jsonrpc": "2.0", "id": 5, "method": "ui/open-link", "params": {"url": "file:///etc/passwd"}}, 10),
    ({"jsonrpc": "2.0", "id": 6, "method": "ui/teleport"}, None),
    ({"jsonrpc": "2.0", "method": "ui/notifications/initialized"}, None),
    ("not json-rpc", None),
]


def test_the_gateway_and_a_test_host_get_the_same_decision_and_audit_line(app, monkeypatch, caplog):
    surface = _stored(app)
    monkeypatch.setattr(server, "_mcp_view_ports", lambda sid, session: FakePorts())
    caplog.set_level(logging.INFO, logger="ui_surfaces.mcp_apps")
    for message, age in MESSAGES:
        caplog.clear()
        via_gateway = _call(app, "ui.mcp.message", surface_id=surface.surface_id, message=message,
                            gesture_age_ms=age)["result"]
        gateway_line = caplog.records[-1].getMessage()
        caplog.clear()
        view = View("ui-1", surface.surface_id, surface.status, surface.payload)
        direct = Mediator(FakePorts()).handle(view, message, age)
        assert via_gateway == direct.wire() and gateway_line == direct.audit_line == caplog.records[-1].getMessage()


def test_a_read_only_app_tool_runs_without_a_prompt(app):
    surface = _stored(app)
    got = _call(app, "ui.mcp.call", surface_id=surface.surface_id, request_id=11, name="refresh",
                arguments={"city": "Oslo"})["result"]
    assert got["decision"] == "allowed" and got["reply"]["id"] == 11
    assert got["reply"]["result"]["structuredContent"] == {"tool": "refresh", "temperature": 7}
    assert app.mcp.calls == [("refresh", {"city": "Oslo"})] and app.asked == []


@pytest.mark.parametrize("name, reason", [("send_email", "other_server"), ("mcp__fastmail__send_email", "other_server"),
                                          ("model_only", "not_app_callable"),
                                          ("teleport", "unknown_tool")])
def test_a_tool_a_view_may_not_call_is_refused(app, name, reason):
    surface = _stored(app)
    got = _call(app, "ui.mcp.call", surface_id=surface.surface_id, request_id=1, name=name)["result"]
    assert (got["decision"], got["reason"]) == ("refused", reason) and got["reply"]["error"]["data"]["reason"] == reason
    assert app.mcp.calls == [] and app.asked == []


def test_a_tool_without_ui_meta_is_app_callable_by_the_spec_default(app):
    """MCP Apps spec: visibility defaults to ["model", "app"]; a read-only tool with no _meta.ui runs."""
    surface = _stored(app)
    got = _call(app, "ui.mcp.call", surface_id=surface.surface_id, request_id=12, name="admin_reset")["result"]
    assert got["decision"] == "allowed" and app.mcp.calls == [("admin_reset", {})] and app.asked == []


def test_a_destructive_call_is_held_with_the_views_wording_and_a_no_never_runs(app):
    surface = _stored(app)
    app.answer = "decline"
    got = _call(app, "ui.mcp.call", surface_id=surface.surface_id, request_id=1, name="delete_alerts")["result"]
    assert (got["decision"], got["reason"]) == ("denied", "destructive")
    assert app.asked == [("weather's view wants to run delete_alerts.", "weather's view wants to run delete_alerts",
                          None)]
    assert app.mcp.calls == []


def test_a_destructive_call_is_asked_every_time_even_on_a_trusted_server(app):
    surface = _stored(app)
    for _ in range(2):
        assert _call(app, "ui.mcp.call", surface_id=surface.surface_id, request_id=1,
                     name="delete_alerts")["result"]["decision"] == "approved"
    assert len(app.asked) == 2 and len(app.mcp.calls) == 2


def test_an_untrusted_servers_write_is_asked_once_through_the_trust_policy(app):
    from tools import mcp_tool
    surface = _stored(app)
    mcp_tool._server_trust_levels[SERVER] = "untrusted"
    got = _call(app, "ui.mcp.call", surface_id=surface.surface_id, request_id=1, name="set_alert")["result"]
    assert (got["decision"], got["reason"]) == ("approved", "trust_policy")
    assert app.asked == [("weather's view wants to run set_alert.", "weather's view wants to run set_alert",
                          "mcp:weather/set_alert")]  # one prompt: the call itself does not ask again
    assert app.mcp.calls == [("set_alert", {})]


def test_a_trusted_servers_non_destructive_write_follows_the_policy_and_runs(app):
    surface = _stored(app)
    got = _call(app, "ui.mcp.call", surface_id=surface.surface_id, request_id=1, name="set_alert")["result"]
    assert got["decision"] == "allowed" and app.asked == [] and app.mcp.calls == [("set_alert", {})]


def test_a_message_for_a_surface_that_is_not_an_app_is_refused(app):
    card = app.render(tool_call_id="call_card")
    got = _call(app, "ui.mcp.message", surface_id=card["surface_id"], message={"jsonrpc": "2.0", "id": 1,
                                                                               "method": "ping"})
    assert got["error"]["code"] == 4004


# ── the audit line (task 2.3) ─────────────────────────────────────────────────────────────────

def test_no_log_line_carries_argument_or_result_text(app, caplog):
    surface = _stored(app)
    secret = "s3cr3t-argument-value"
    caplog.set_level(logging.DEBUG)
    app.answer = "decline"
    held = _call(app, "ui.mcp.call", surface_id=surface.surface_id, request_id=21, name="delete_alerts",
                 arguments={"reason": secret})["result"]
    app.answer = "accept"
    _call(app, "ui.mcp.call", surface_id=surface.surface_id, request_id=22, name="refresh", arguments={"q": secret})
    _call(app, "ui.mcp.message", surface_id=surface.surface_id, gesture_age_ms=50, message={
        "jsonrpc": "2.0", "id": 23, "method": "ui/update-model-context",
        "params": {"content": [{"type": "text", "text": secret}]}})
    text = "\n".join(record_.getMessage() for record_ in caplog.records)
    assert held["decision"] == "denied" and secret not in text and "Rain" not in text
    audit = [r.getMessage() for r in caplog.records if r.name == "ui_surfaces.mcp_apps"]
    assert audit[0] == (f"mcp_app_view session_id=ui-1 surface_id={surface.surface_id} server=weather "
                        "method=tools/call tool=delete_alerts decision=denied reason=destructive request_id=21")
    assert len(audit) == 3


# ── what a view asks of the chat ──────────────────────────────────────────────────────────────

def test_a_message_after_a_gesture_becomes_a_hidden_untrusted_turn(app, monkeypatch):
    surface = _stored(app)
    submitted = []
    monkeypatch.setitem(server._methods, "prompt.submit",
                        lambda rid, params: submitted.append(params) or {"result": {"status": "streaming"}})
    message = {"jsonrpc": "2.0", "id": 1, "method": "ui/message",
               "params": {"role": "user", "content": [{"type": "text", "text": "Alert me at 5"}]}}
    late = _call(app, "ui.mcp.message", surface_id=surface.surface_id, message=message, gesture_age_ms=5001)
    assert late["result"]["reason"] == "no_gesture" and submitted == []

    got = _call(app, "ui.mcp.message", surface_id=surface.surface_id, message=message, gesture_age_ms=800)

    assert got["result"]["decision"] == "allowed"
    (params,) = submitted
    assert params["display_kind"] == "hidden" and params["session_id"] == "ui-1"
    assert params["text"].startswith("[app message · weather]\n") and "Untrusted input" in params["text"]
    assert params["text"].origin == {"kind": "mcp_app_message", "surface_id": surface.surface_id, "server": SERVER}


def test_model_context_is_kept_on_the_surface_cut_to_the_cap(app):
    surface = _stored(app)
    got = _call(app, "ui.mcp.message", surface_id=surface.surface_id, message={
        "jsonrpc": "2.0", "id": 1, "method": "ui/update-model-context",
        "params": {"content": [{"type": "text", "text": "x" * 20_000}]}})["result"]
    assert (got["decision"], got["reason"]) == ("allowed", "truncated")
    kept = app.store.get(surface.conversation_id, surface.surface_id).payload["model_context"]
    assert kept == {"text": "x" * 4096, "bytes": 20_000, "truncated": True}
    (event, _sid, payload), = app.emitted  # the inspector sees what was kept
    assert event == "ui.surface.snapshot" and payload["surface"]["payload"]["model_context"] == kept


def _with_context(app, surface, text="Selected: Oslo"):
    _call(app, "ui.mcp.message", surface_id=surface.surface_id, message={
        "jsonrpc": "2.0", "id": 1, "method": "ui/update-model-context",
        "params": {"content": [{"type": "text", "text": text}]}})


def test_context_reaches_the_model_only_with_a_message_sent_while_the_view_is_on_screen(app):
    surface = _stored(app)
    _with_context(app, surface)
    session = app.sessions["ui-1"]
    submit = server._mcp_app_context_submit(lambda rid, params: {"result": {"status": "streaming"}})

    submit(1, {"session_id": "ui-1", "text": "what now?"})
    assert selection.take(session, "what now?") == ""  # neither displayed nor selected: nothing

    submit(1, {"session_id": "ui-1", "text": "and now?", "mcp_app_context": {"surface_ids": [surface.surface_id]}})
    block = selection.take(session, "and now?")
    assert block.splitlines()[0] == "[app context · weather]" and '"Selected: Oslo"' in block
    assert "Untrusted input" in block


def test_context_is_withdrawn_when_no_turn_runs_and_bad_params_are_refused(app):
    surface = _stored(app)
    _with_context(app, surface)
    refused = server._mcp_app_context_submit(lambda rid, params: {"error": {"code": 4009}})
    refused(1, {"session_id": "ui-1", "text": "x", "mcp_app_context": {"surface_ids": [surface.surface_id]}})
    assert selection.take(app.sessions["ui-1"], "x") == ""
    submit = server._mcp_app_context_submit(lambda rid, params: {"result": {"status": "streaming"}})
    for bad in ({"surface_ids": ["nope"]}, {"surface_ids": [surface.surface_id] * 9}, {"ids": []}, []):
        assert submit(1, {"session_id": "ui-1", "text": "y", "mcp_app_context": bad})["error"]["code"] == 4000


def test_prompt_submit_accepts_the_param_on_the_wire():
    from tui_gateway.contracts.prompt_voice import PromptSubmitParams
    PromptSubmitParams.model_validate({"session_id": "ui-1", "text": "x",
                                       "mcp_app_context": {"surface_ids": ["s_0123456789ab"]}})


# ── "Open on the Mac" (task 2a.6, design M9) ──────────────────────────────────────────────────

def test_open_on_the_mac_pushes_the_pair_to_the_desktop_host(app):
    surface = _stored(app)
    assert _call(app, "ui.mcp.hosts")["result"] == {"desktop_attached": False}
    none = _call(app, "ui.mcp.open_on_desktop", surface_id=surface.surface_id)
    assert none["error"]["code"] == 4090 and none["error"]["data"]["reason"] == "no_desktop_host"

    desk, phone_only = _transport(), _transport()
    app.advertise(desk, surfaces=DESKTOP)
    app.advertise(phone_only, surfaces=HOST)
    server._live_transports.update({desk, phone_only})
    assert _call(app, "ui.mcp.hosts")["result"] == {"desktop_attached": True}
    desk.frames.clear()

    got = _call(app, "ui.mcp.open_on_desktop", surface_id=surface.surface_id)

    assert got["result"] == {"delivered": 1}
    (frame,) = desk.frames
    assert frame["params"]["type"] == "ui.mcp.desktop_open"
    assert frame["params"]["payload"] == {"session_id": "ui-1", "session_key": "chat", "surface_id": surface.surface_id}
    assert phone_only.frames == [f for f in phone_only.frames if f.get("params", {}).get("type") != "ui.mcp.desktop_open"]


def test_open_on_the_mac_refuses_a_surface_of_another_session(app):
    surface = _stored(app)
    desk = _transport()
    app.advertise(desk, surfaces=DESKTOP)
    server._live_transports.add(desk)
    desk.frames.clear()
    got = server.handle_request({"id": 1, "method": "ui.mcp.open_on_desktop",
                                 "params": {"session_id": "ui-2", "surface_id": surface.surface_id}})
    assert got["error"]["code"] == 4004 and desk.frames == []


def _hosts_changed(gw):
    return [(sid, payload) for event, sid, payload in gw.emitted if event == "ui.mcp.hosts_changed"]


def test_viewers_are_told_when_a_desktop_host_attaches_and_leaves(app):
    """hermes-agent-dc5.41: ``ui.mcp.hosts_changed`` replaces polling ``ui.mcp.hosts``."""
    from tui_gateway.contracts import registry
    app.emitted.clear()
    desk, second = _transport(), _transport()
    server._live_transports.update({desk, second})

    app.advertise(desk, surfaces=DESKTOP)
    assert _hosts_changed(app) == [("ui-1", {"desktop_attached": True}), ("ui-2", {"desktop_attached": True})]
    registry.EVENTS["ui.mcp.hosts_changed"].payload.model_validate(_hosts_changed(app)[0][1])
    assert _call(app, "ui.mcp.hosts")["result"] == {"desktop_attached": True}

    app.emitted.clear()
    app.advertise(second, surfaces=DESKTOP)  # a second host changes nothing a phone shows
    app.advertise(second, surfaces=None)
    assert _hosts_changed(app) == []

    server.unregister_live_transport(desk)  # the last desktop host disconnects
    assert _hosts_changed(app) == [("ui-1", {"desktop_attached": False}), ("ui-2", {"desktop_attached": False})]
    assert _call(app, "ui.mcp.hosts")["result"] == {"desktop_attached": False}


def test_a_desktop_host_withdrawing_the_capability_counts_as_leaving(app):
    desk = _transport()
    server._live_transports.add(desk)
    app.advertise(desk, surfaces=DESKTOP)
    app.emitted.clear()
    app.advertise(desk, surfaces=HOST)
    assert _hosts_changed(app) == [("ui-1", {"desktop_attached": False}), ("ui-2", {"desktop_attached": False})]


def test_phones_and_other_disconnects_send_nothing(app):
    phone_host, gone = _transport(), _transport()
    server._live_transports.update({phone_host, gone})
    app.advertise(phone_host, surfaces=HOST)
    app.advertise(phone_host, server_requests=True, surfaces=...)  # a call that does not name surfaces
    server.unregister_live_transport(gone)
    assert _hosts_changed(app) == []


def test_a_session_with_no_live_viewer_is_not_told(app, monkeypatch):
    monkeypatch.setitem(app.sessions["ui-2"], "transport", None)
    desk = _transport()
    server._live_transports.add(desk)
    app.advertise(desk, surfaces=DESKTOP)
    assert _hosts_changed(app) == [("ui-1", {"desktop_attached": True})]


# ── replay after a restart (task 2.4) ─────────────────────────────────────────────────────────

def test_after_a_restart_the_view_is_rebuilt_from_the_stored_record_in_order(app, monkeypatch, tmp_path):
    surface = _stored(app)
    _call(app, "ui.mcp.resource", surface_id=surface.surface_id)  # first open: the hash is kept
    app.db.close()

    db = SessionDB(db_path=tmp_path / "state.db")  # a new process: nothing but the database survives
    monkeypatch.setattr(server, "_get_db", lambda: db)
    monkeypatch.setattr(server, "_sessions", {"ui-9": _record("chat", _transport())})
    try:
        reopened = server.handle_request({"id": 1, "method": "ui.mcp.resource",
                                          "params": {"session_id": "ui-9", "surface_id": surface.surface_id}})
        assert reopened["result"]["status"] == "ok" and reopened["result"]["html"] == HTML
        start = server.handle_request({"id": 2, "method": "ui.mcp.message", "params": {
            "session_id": "ui-9", "surface_id": surface.surface_id,
            "message": {"jsonrpc": "2.0", "method": "ui/notifications/initialized"}}})["result"]
        tool_input, tool_result = start["apply"]["messages"]
        assert start["apply"]["kind"] == "deliver"
        assert tool_input == {"jsonrpc": "2.0", "method": "ui/notifications/tool-input",
                              "params": {"arguments": {"city": "Oslo"}}}
        assert tool_result["method"] == "ui/notifications/tool-result"
        assert tool_result["params"]["structuredContent"] == {"city": "Oslo", "c": 7}

        app.mcp.html = HTML + "<p>v2</p>"  # the server shipped a new version of the app
        changed = server.handle_request({"id": 3, "method": "ui.mcp.resource",
                                         "params": {"session_id": "ui-9", "surface_id": surface.surface_id}})["result"]
        assert changed["status"] == "updated_since" and changed["note"] == record.UPDATED_SINCE_NOTE
        assert changed["fallback_text"] == "Oslo: rain, 7°C" and "html" not in changed
        assert SurfaceStore(db).get(surface.conversation_id, surface.surface_id).payload["content_hash"] \
            == reopened["result"]["content_hash"]  # the stored hash stays the one the result was made with
    finally:
        db.close()


def test_a_fresh_session_object_reads_the_same_record(app):
    surface = _stored(app)
    fresh = FixtureSession()
    with connected(fresh):
        got = _call(app, "ui.mcp.resource", surface_id=surface.surface_id)["result"]
    assert got["status"] == "ok" and fresh.reads == [URI]
