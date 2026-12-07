"""UI surfaces over the shared JSON-RPC surface (docs/ui-surfaces.md).

Real dispatch, a real SessionDB, the real validator and store; only the socket and the model are
replaced. Covers negotiation, the per-session toolset, the ``ui_render`` tool's gateway half and its
transcript row, the reads, the events, and ``ui.surface.action`` with its hidden follow-up turn.
"""

import json
import logging
import threading
from types import SimpleNamespace

import pytest

from hermes_state import SessionDB
from tests.ui_surfaces.conftest import honest, load
from tui_gateway import server
from ui_surfaces import a2ui, actions, limits
from ui_surfaces.store import SurfaceStore

# The golden envelopes replayed here are catalog version 1 payloads, so this viewer draws version 1 (as the
# app did before catalog 1.1); test_ui_surfaces_catalog_versions.py covers version 1.1 viewers.
HERMES = a2ui.HERMES_V1_CATALOG_ID
SURFACES = {"schema": 1, "renderers": {"a2ui": {"versions": ["1.0"], "catalogs": [HERMES]}},
            "max_payload_bytes": 262144}

CARD = honest(load("render/valid_follow_up_card.json")["tool_args"])
METRIC = honest(load("render/valid_metric_card.json")["tool_args"])


class _Transport:
    """A client connection: records the frames written to it."""

    def __init__(self) -> None:
        self.frames: list = []

    def write(self, frame) -> bool:
        self.frames.append(frame)
        return True


def _transport() -> _Transport:
    return _Transport()


def _record(key: str, transport, **extra) -> dict:
    return {"session_key": key, "history": [], "history_lock": threading.RLock(), "history_version": 0,
            "transport": transport, "agent": None, "running": False, "attached_images": [], **extra}


@pytest.fixture
def gw(monkeypatch, tmp_path):
    """Two live sessions on two stored conversations: ``ui-1`` → ``chat`` and ``ui-2`` → ``other``."""
    db = SessionDB(db_path=tmp_path / "state.db")
    for key in ("chat", "other"):
        db.create_session(key, source="desktop")
    monkeypatch.setattr(server, "_get_db", lambda: db)
    phone, other = _transport(), _transport()
    sessions = {"ui-1": _record("chat", phone), "ui-2": _record("other", other)}
    monkeypatch.setattr(server, "_sessions", sessions)
    emitted: list = []
    monkeypatch.setattr(server, "_emit", lambda event, sid, payload=None: emitted.append((event, sid, payload)))

    def call(method, *, session_id="ui-1", via=None, **params):
        return server.dispatch({"id": 1, "method": method, "params": {"session_id": session_id, **params}},
                               transport=via or sessions[session_id]["transport"])

    def advertise(transport=phone, surfaces=SURFACES, **params):
        body = {"server_requests": True, **params, **({"surfaces": surfaces} if surfaces is not ... else {})}
        return server.dispatch({"id": 1, "method": "client.capabilities", "params": body}, transport=transport)

    def render(args=CARD, *, session_id="ui-1", tool_call_id="call_1", **over):
        """One ``ui_render`` tool call inside a turn of *session_id*, then the row flush a real turn does."""
        from tools.ui_render_tool import ui_render_tool
        key = sessions[session_id]["session_key"]
        from tools.approval_context import reset_current_observability_context, set_current_observability_context
        tokens = server._set_session_context(key, ui_session_id=session_id)
        ids = set_current_observability_context(tool_call_id=tool_call_id or "")
        try:
            result = json.loads(ui_render_tool({**args, **over}))
        finally:
            reset_current_observability_context(ids)
            server._clear_session_context(tokens)
        if tool_call_id and "error" not in result:
            tip = db.get_compression_tip(key) or key
            if not db.tool_result_row_ids(tip, tool_call_id):
                db.append_message(tip, "assistant", "", tool_calls=[
                    {"id": tool_call_id, "type": "function", "function": {"name": "ui_render", "arguments": "{}"}}])
                db.append_message(tip, "tool", json.dumps(result), tool_name="ui_render", tool_call_id=tool_call_id)
            server._on_tool_progress(session_id, "tool.completed", "ui_render", None, None, result=json.dumps(result))
        return result

    yield SimpleNamespace(db=db, sessions=sessions, phone=phone, other=other, emitted=emitted, call=call,
                          advertise=advertise, render=render, store=SurfaceStore(db))
    db.close()


# ── negotiation and capabilities ────────────────────────────────────────────
def test_client_capabilities_accepts_surfaces_and_answers_with_the_gateways(gw):
    fixture = load("capabilities/client_capabilities.json")

    response = server.dispatch(fixture["request"], transport=gw.phone)

    assert response["result"]["surfaces"] == fixture["response_result_subset"]["surfaces"] == {
        "schema": 1, "max_payload_bytes": limits.MAX_PAYLOAD_BYTES}
    assert "clarify" in response["result"]["server_requests"]  # the rest of the result is unchanged
    support = server._surface_viewers("ui-1")
    assert [bool(server._surface_toolset_offered(sid)) for sid in ("ui-1", "ui-2")] == [True, False]
    assert len(support) == 1


def test_surfaces_are_kept_per_connection_and_a_call_without_the_key_changes_nothing(gw):
    gw.advertise()
    assert server._surface_toolset_offered("ui-1")

    gw.advertise(surfaces=..., desktop_local=False)  # the Desktop's second call names other keys only
    assert server._surface_toolset_offered("ui-1")

    assert "result" in gw.advertise(surfaces=None)  # an explicit null withdraws it
    assert not server._surface_toolset_offered("ui-1")
    assert "result" in gw.advertise(surfaces={**SURFACES, "a_future_key": True})  # unknown keys inside are ignored
    assert server._surface_toolset_offered("ui-1")
    rejected = server.dispatch({"id": 1, "method": "client.capabilities", "params": {"surface": SURFACES}},
                               transport=gw.phone)
    assert rejected["error"]["code"] == 4000  # an unknown top-level key is still a client bug


def test_session_info_advertises_the_surface_capabilities_it_serves(gw):
    from tui_gateway.contracts.registry import METHODS
    for info in (server._session_info(None, gw.sessions["ui-1"]), server._lazy_info_route(gw.sessions["ui-1"], {})):
        assert {"ui.surfaces", "ui.a2ui", "ui.ask"} <= set(info["capabilities"])
        assert "threads.roster" in info["capabilities"]  # beside the thread keys, not instead of them
    assert set(load("capabilities/client_capabilities.json")["session_info_capabilities_subset"]) <= set(
        info["capabilities"])
    for name in ("ui.surface.get", "ui.surface.list", "ui.surface.action"):
        assert name in METHODS and name in server._methods


# ── the toolset is offered per session ──────────────────────────────────────
def test_the_toolset_is_folded_in_only_for_a_session_with_a_viewer_that_advertised_surfaces(gw):
    assert server._surface_session_toolsets("ui-1", ["file", "web"], None) == (["file", "web"], None)

    gw.advertise()

    assert server._surface_session_toolsets("ui-1", ["file", "web"], None) == (["file", "web", "ui_surfaces"], None)
    assert server._surface_session_toolsets("ui-2", ["file", "web"], ["x"]) == (["file", "web"], ["x"])
    # An unrestricted selection (None, the usual chat) is spelled out with the toolset added where a viewer
    # draws surfaces (this one advertised no canvas renderer), and stays None where none does.
    from toolsets import spelled_unrestricted
    assert server._surface_session_toolsets("ui-1", None, None) == ([*spelled_unrestricted(), "ui_surfaces"], None)
    assert server._surface_session_toolsets("ui-2", None, ["x"]) == (None, ["x", "ui_surfaces", "ui_canvas", "ui_mock"])
    # A selection that names it without a capable viewer loses it.
    assert server._surface_session_toolsets("ui-2", ["file", "ui_surfaces"], None) == (["file"], None)


def test_mixed_viewers_one_capable_is_enough_and_the_caller_counts_before_it_is_attached(gw):
    tablet = _transport()
    gw.sessions["ui-1"]["transport"] = server.FanoutTransport(gw.phone, tablet)
    assert not server._surface_toolset_offered("ui-1")

    gw.advertise(tablet)

    assert server._surface_toolset_offered("ui-1")
    newcomer = _transport()
    gw.advertise(newcomer)
    token = server.bind_transport(newcomer)
    try:  # an agent built for a request of a connection the record does not name yet
        assert server._surface_toolset_offered("ui-2")
    finally:
        server.reset_transport(token)
    assert not server._surface_toolset_offered("ui-2")


def test_the_tool_is_in_the_agents_tool_list_exactly_when_the_toolset_is(gw):
    import model_tools
    with_surfaces = {d["function"]["name"] for d in model_tools.get_tool_definitions(
        enabled_toolsets=["file", "ui_surfaces"], quiet_mode=True)}
    without = {d["function"]["name"] for d in model_tools.get_tool_definitions(
        enabled_toolsets=["file"], quiet_mode=True)}
    narrowed = {d["function"]["name"] for d in model_tools.get_tool_definitions(
        enabled_toolsets=None, disabled_toolsets=["ui_surfaces"], quiet_mode=True)}

    assert "ui_render" in with_surfaces and "ui_render" not in without and "ui_render" not in narrowed
    from toolsets import _HERMES_CORE_TOOLS, TOOLSETS
    assert "ui_render" not in _HERMES_CORE_TOOLS
    # ``ui_render_only`` lets delegation subtract the one tool from the bundle (1efd7634d9); viewer-negotiated too.
    assert [name for name, spec in TOOLSETS.items() if "ui_render" in spec["tools"]] == ["ui_surfaces", "ui_render_only"]
    from tools.tool_search import is_deferrable_tool_name
    assert not is_deferrable_tool_name("ui_render")  # once offered it is a direct tool, never behind tool_search


def test_a_tool_refresh_keeps_the_build_time_decision(gw):
    built_with = SimpleNamespace(enabled_toolsets=["file", "ui_surfaces"], disabled_toolsets=None)
    built_without = SimpleNamespace(enabled_toolsets=["file"], disabled_toolsets=None)
    unrestricted_without = SimpleNamespace(enabled_toolsets=None, disabled_toolsets=["ui_surfaces"])

    assert server._carry_surface_toolset(built_with, ["file", "web"], None) == (["file", "web", "ui_surfaces"], None)
    gw.advertise()  # a viewer that attaches later does not change a built agent's tools
    assert server._carry_surface_toolset(built_without, ["file", "web"], None) == (["file", "web"], None)
    assert server._carry_surface_toolset(unrestricted_without, None, []) == (None, ["ui_surfaces", "ui_canvas", "ui_mock"])


# ── ui_render ───────────────────────────────────────────────────────────────
def test_render_stores_the_surface_sends_a_snapshot_and_reports_a_capable_viewer(gw):
    gw.advertise()

    result = gw.render()

    surface = gw.store.find_by_name("chat", "option_compare")
    assert result["surface_id"] == surface.surface_id and result["revision"] == 1
    assert result["viewer_can_draw"] is True and result["actions"] == ["pick_option", "start_thread"]
    assert "drawing it" in result["message"]
    (event, sid, payload), = gw.emitted
    assert (event, sid) == ("ui.surface.snapshot", "ui-1")
    envelope = payload["surface"]
    golden = load("render/valid_follow_up_card.json")["envelope"]
    volatile = {"surface_id", "created_at", "updated_at", "payload"}
    assert {k: v for k, v in envelope.items() if k not in volatile} == {
        k: v for k, v in golden.items() if k not in volatile}
    assert json.dumps(envelope["payload"]) == json.dumps(golden["payload"]).replace(
        golden["surface_id"], surface.surface_id)
    assert "message_id" not in envelope  # the transcript row does not exist while the tool runs
    server._contracts.check_payload(event, payload)


def test_render_without_a_capable_viewer_still_stores_and_tells_the_model(gw):
    result = gw.render()  # nobody advertised surfaces

    assert result["viewer_can_draw"] is False and "sees only your text" in result["message"]
    assert gw.store.find_by_name("chat", "option_compare").revision == 1
    assert [event for event, _sid, _payload in gw.emitted] == ["ui.surface.snapshot"]


def test_render_with_mixed_viewers_draws_for_the_capable_one_within_its_limit(gw):
    tablet = _transport()
    gw.sessions["ui-1"]["transport"] = server.FanoutTransport(gw.phone, tablet)
    gw.advertise(tablet, {**SURFACES, "max_payload_bytes": 600})

    refused = gw.render()  # the card is larger than the capable viewer's 600 bytes
    drawn = gw.render({"name": "tiny", "title": "Tiny", "fallback_text": "Hi.", "a2ui": 'root = Text("Hi")'},
                      tool_call_id="call_2")

    assert refused["reason"] == "too_large" and "600" in refused["error"]
    assert drawn["viewer_can_draw"] is True


def test_a_viewer_that_only_knows_another_catalog_gets_surfaces_checked_against_it(gw):
    gw.advertise(surfaces={"schema": 1, "renderers": {"a2ui": {"versions": ["1.0"], "catalogs": [a2ui.BASIC_CATALOG_ID]}}})

    refused = gw.render(METRIC)  # Metric is a Hermes component
    drawn = gw.render({"name": "plain", "title": "Plain", "fallback_text": "Hi.", "a2ui": 'root = Text("Hi")'})

    assert refused["reason"] == "unknown_component"
    assert drawn["viewer_can_draw"] and gw.store.find_by_name("chat", "plain").catalog_id == a2ui.BASIC_CATALOG_ID
    gw.advertise(surfaces={"schema": 1, "renderers": {"a2ui": {"versions": ["1.0"], "catalogs": ["https://x/y.json"]}}})
    assert gw.render({"name": "plain", "title": "Plain", "fallback_text": "Hi.", "a2ui": 'root = Text("Hi")'},
                     tool_call_id="call_9")["reason"] == "no_shared_catalog"


@pytest.mark.parametrize("fixture", ["invalid_unknown_component", "invalid_missing_fallback",
                                     "invalid_malformed_express", "invalid_malformed_json",
                                     "invalid_malformed_a2ui"])
def test_a_refused_render_comes_back_as_the_tool_result_and_stores_and_sends_nothing(gw, fixture):
    case = load(f"render/{fixture}.json")
    gw.advertise()

    result = gw.render(case["tool_args"])

    assert result == case["expect"]["tool_result"]
    assert gw.store.list_for("chat") == [] and gw.emitted == []


@pytest.mark.parametrize("over, reason", [({"name": "Bad Name"}, "invalid_name"), ({"name": ""}, "invalid_name"),
                                          ({"title": ""}, "invalid_title"), ({"data": "[1]"}, "invalid_data"),
                                          ({"data": "{nope"}, "invalid_data"), ({"a2ui": ""}, "empty")])
def test_argument_errors(gw, over, reason):
    assert gw.render(**over)["reason"] == reason
    assert gw.store.list_for("chat") == []


def test_calling_again_with_the_same_name_updates_the_surface(gw):
    gw.advertise()
    first = gw.render()

    second = gw.render(tool_call_id="call_2", title="Option comparison (updated)")

    assert second["surface_id"] == first["surface_id"] and second["revision"] == 2
    assert "updated at revision 2" in second["message"]
    assert [payload["surface"]["revision"] for _e, _s, payload in gw.emitted] == [1, 2]
    assert gw.emitted[-1][2]["surface"]["title"] == "Option comparison (updated)"
    assert len(gw.store.list_for("chat")) == 1
    # A refused update leaves the stored revision alone.
    assert "error" in gw.render(tool_call_id="call_3", a2ui='root = Nope("x")')
    assert gw.store.find_by_name("chat", "option_compare").revision == 2


def test_the_tool_refuses_outside_a_gateway_turn_and_in_a_background_thread(gw):
    from agent.delegation_context import delegated_child_context
    from tools.ui_render_tool import ui_render_tool

    assert "cannot show surfaces" in json.loads(ui_render_tool(CARD))["error"]  # no session context at all
    with delegated_child_context("chat"):
        assert "background thread" in json.loads(ui_render_tool(CARD))["error"]
    assert gw.store.list_for("chat") == []


# ── the transcript row ──────────────────────────────────────────────────────
def test_the_tool_result_row_is_annotated_once_it_is_stored(gw):
    gw.advertise()
    result = gw.render()

    surface = gw.store.find_by_name("chat", "option_compare")
    (row_id,) = gw.db.tool_result_row_ids("chat", "call_1")
    row = next(m for m in gw.db.get_messages("chat") if m["id"] == row_id)
    assert surface.message_id == row_id
    assert row["display_kind"] == "ui_surface"
    assert row["display_metadata"] == {
        "surface_id": result["surface_id"], "name": "option_compare", "renderer": "a2ui", "revision": 1,
        "title": "Option comparison", "status": "ready", "fallback_text": CARD["fallback_text"]}
    assert set(row["display_metadata"]) == set(load("history/ui_surface_row.json")["row"]["display_metadata"])
    assert json.loads(row["content"]) == result  # what the model reads is what the tool returned

    gw.render(tool_call_id="call_2", title="Renamed")  # an update refreshes the first row's metadata

    refreshed = next(m for m in gw.db.get_messages("chat") if m["id"] == row_id)["display_metadata"]
    assert (refreshed["revision"], refreshed["title"]) == (2, "Renamed")
    second_row = next(m for m in gw.db.get_messages("chat") if m.get("tool_call_id") == "call_2" and m["role"] == "tool")
    assert not second_row.get("display_kind")  # the surface keeps its place: one row, the first
    assert gw.call("ui.surface.get", surface_id=result["surface_id"])["result"]["surface"]["message_id"] == str(row_id)


def test_a_read_annotates_a_row_the_completion_hook_missed(gw):
    result = gw.render(tool_call_id=None)  # a runtime that reports no tool-call id: no anchor is recorded
    assert gw.store.find_by_name("chat", "option_compare").anchor_tool_call_id is None
    assert "message_id" not in gw.call("ui.surface.get", surface_id=result["surface_id"])["result"]["surface"]

    from tools.ui_render_tool import ui_render_tool  # a call whose completion event never fired
    from tools.approval_context import reset_current_observability_context, set_current_observability_context
    tokens = server._set_session_context("chat", ui_session_id="ui-1")
    ids = set_current_observability_context(tool_call_id="call_late")
    try:
        late = json.loads(ui_render_tool({**METRIC}))
    finally:
        reset_current_observability_context(ids)
        server._clear_session_context(tokens)
    gw.db.append_message("chat", "tool", json.dumps(late), tool_name="ui_render", tool_call_id="call_late")

    listed = gw.call("ui.surface.list")["result"]["surfaces"]

    (row_id,) = gw.db.tool_result_row_ids("chat", "call_late")
    assert {s["name"]: s.get("message_id") for s in listed} == {"option_compare": None, "deploy_status": str(row_id)}


# ── reads ───────────────────────────────────────────────────────────────────
def test_get_returns_the_whole_surface_and_list_the_summaries(gw):
    gw.advertise()
    card, metric = gw.render(), gw.render(METRIC, tool_call_id="call_2")

    got = gw.call("ui.surface.get", surface_id=card["surface_id"])["result"]["surface"]
    listed = gw.call("ui.surface.list")["result"]

    assert got["payload"]["messages"][0]["createSurface"]["surfaceId"] == card["surface_id"]
    assert (got["revision"], got["status"], got["renderer"], got["renderer_version"], got["catalog_id"]) == (
        1, "ready", "a2ui", "1.0", HERMES)
    assert [s["surface_id"] for s in listed["surfaces"]] == [card["surface_id"], metric["surface_id"]]
    assert all("payload" not in s for s in listed["surfaces"]) and listed["open_asks"] == []
    assert set(got) == set(load("reads/get_persisted.json")["response"]["result"]["surface"])
    assert gw.call("ui.surface.list", session_id="ui-2")["result"] == {"surfaces": [], "open_asks": []}


def test_the_snapshot_and_a_get_carry_the_size_hint_and_a_list_row_does_not(gw):
    gw.advertise()
    metric = gw.render(METRIC, tool_call_id="call_2")
    hint = load("render/valid_metric_card.json")["envelope"]["size_hint"]

    (event, _sid, payload), = gw.emitted
    got = gw.call("ui.surface.get", surface_id=metric["surface_id"])["result"]["surface"]
    listed, = gw.call("ui.surface.list")["result"]["surfaces"]

    assert event == "ui.surface.snapshot" and payload["surface"]["size_hint"] == hint == got["size_hint"]
    assert hint["blocks"] == [{"kind": "text", "lines": 3}, {"kind": "rows", "count": 3}]
    assert "size_hint" not in listed
    server._contracts.check_payload(event, payload)


def test_a_surface_survives_the_gateway_restarting(gw, monkeypatch):
    gw.advertise()
    card = gw.render()
    before = gw.call("ui.surface.get", surface_id=card["surface_id"])["result"]

    # A restart: every in-memory record is gone, the client resumes the stored conversation under a new live id.
    monkeypatch.setattr(server, "_sessions", {"ui-9": _record("chat", gw.phone)})

    after = server.dispatch({"id": 1, "method": "ui.surface.get", "params": {
        "session_id": "ui-9", "surface_id": card["surface_id"]}}, transport=gw.phone)["result"]
    assert after == before


def test_reads_reject_unknown_params_missing_ids_and_unknown_sessions(gw):
    card = gw.render()

    assert gw.call("ui.surface.get", surface_id=card["surface_id"], extra=1)["error"]["code"] == 4000
    assert gw.call("ui.surface.list", surface_id=card["surface_id"])["error"]["code"] == 4000
    assert gw.call("ui.surface.get")["error"]["code"] == 4000
    assert gw.call("ui.surface.get", session_id="gone", via=gw.phone, surface_id=card["surface_id"])["error"]["code"] == 4001
    assert gw.call("ui.surface.list", session_id="gone", via=gw.phone)["error"]["code"] == 4001


def test_another_sessions_surface_is_refused_exactly_like_a_missing_one(gw):
    card = gw.render()
    fixture = load("reads/get_unknown.json")["response"]["error"]

    foreign = gw.call("ui.surface.get", session_id="ui-2", surface_id=card["surface_id"])["error"]
    missing = gw.call("ui.surface.get", session_id="ui-2", surface_id="s_ffffffffffff")["error"]

    assert foreign == missing == fixture
    assert gw.call("ui.surface.list", session_id="ui-2")["result"]["surfaces"] == []
    acted = gw.call("ui.surface.action", session_id="ui-2", surface_id=card["surface_id"], revision=1,
                    action="pick_option", request_id="r-1", context={})["error"]
    assert acted == load("actions/refusal_unknown_surface.json")["response"]["error"]


# ── events ──────────────────────────────────────────────────────────────────
def test_status_and_removed_events_follow_the_store_and_validate(gw):
    gw.advertise()
    card = gw.render()
    gw.emitted.clear()

    waiting = server._surface_set_status("ui-1", card["surface_id"], "waiting", "ask")
    same = server._surface_set_status("ui-1", card["surface_id"], "waiting")
    removed = server._surface_set_status("ui-1", card["surface_id"], "removed")
    server._publish_surface_patch("ui-1", removed, 2, [{"version": "1.0", "updateDataModel": {
        "surfaceId": card["surface_id"], "path": "/choice", "value": ["A"]}}], status=True)

    assert (waiting.revision, same.revision, removed.revision) == (2, 2, 3)
    assert gw.emitted == [
        ("ui.surface.status", "ui-1", {"surface_id": card["surface_id"], "revision": 2, "status": "waiting",
                                       "reason": "ask"}),
        ("ui.surface.removed", "ui-1", {"surface_id": card["surface_id"], "revision": 3}),
        ("ui.surface.patch", "ui-1", {"surface_id": card["surface_id"], "base_revision": 2, "revision": 3,
                                      "status": "removed", "messages": gw.emitted[-1][2]["messages"]})]
    for event, _sid, payload in gw.emitted:
        server._contracts.check_payload(event, payload)
    assert server._surface_set_status("ui-2", card["surface_id"], "removed") is None  # not that session's
    # Removed: the row keeps the title and the fallback text, marked removed.
    (row_id,) = gw.db.tool_result_row_ids("chat", "call_1")
    metadata = next(m for m in gw.db.get_messages("chat") if m["id"] == row_id)["display_metadata"]
    assert (metadata["status"], metadata["title"], metadata["fallback_text"]) == (
        "removed", "Option comparison", CARD["fallback_text"])


def test_surface_events_are_ordinary_async_events_and_no_turn_recovery_page_exists_to_carry_them(gw, monkeypatch):
    """Clients fail a whole turn-recovery page on an event type they do not expect there. This gateway
    serves no ``turn.reconcile``; surface events travel only as async ``event`` frames to the session's
    transport, each with a type under ``ui.surface.``. If a turn-recovery method is ever added here it
    must leave these types out, and this test is where that is decided."""
    monkeypatch.undo()
    monkeypatch.setattr(server, "_get_db", lambda: gw.db)
    monkeypatch.setattr(server, "_sessions", gw.sessions)
    gw.advertise()

    card = gw.render()
    server._surface_set_status("ui-1", card["surface_id"], "removed")

    frames = [f for f in gw.phone.frames if f.get("method") == "event"]
    assert [f["params"]["type"] for f in frames] == ["ui.surface.snapshot", "ui.surface.removed"]
    assert all(f["params"]["session_id"] == "ui-1" and set(f) == {"jsonrpc", "method", "params"} for f in frames)
    assert gw.other.frames == []  # only the owning session's clients
    assert not [name for name in server._methods if name.startswith("turn.")]
    from tui_gateway.contracts.registry import EVENTS
    assert {name for name in EVENTS if name.startswith("ui.surface.")} == {
        "ui.surface.snapshot", "ui.surface.patch", "ui.surface.status", "ui.surface.removed",
        "ui.surface.stream", "ui.surface.stream_abort"}  # the last two only to clients that advertised streaming


# ── actions ─────────────────────────────────────────────────────────────────
@pytest.fixture
def submitted(gw, monkeypatch):
    """Record what ``ui.surface.action`` hands to ``prompt.submit``; the list's ``answer`` is its reply."""
    calls: list = []
    calls_answer = {"result": {"status": "streaming"}}

    def submit(rid, params):
        calls.append(params)
        return {"jsonrpc": "2.0", "id": rid, **calls_answer}
    monkeypatch.setitem(server._methods, "prompt.submit", submit)
    return SimpleNamespace(calls=calls, answer=calls_answer)


def _act(gw, card_id, **over):
    params = dict(surface_id=card_id, revision=1, action="pick_option", request_id="req-1",
                  context={"option": ["B"]})
    params.update(over)
    return gw.call("ui.surface.action", **params)


def test_a_follow_up_is_submitted_as_a_hidden_prompt_with_the_labelled_block(gw, submitted):
    card = gw.render()

    response = _act(gw, card["surface_id"])

    assert (response["result"]["kind"], response["result"]["revision"]) == ("follow_up", 1)
    assert submitted.calls == [{
        "session_id": "ui-1", "display_kind": "hidden",
        "text": f"[surface action]\n{actions.UNTRUSTED_NOTE}\n"
                f"surface: \"option_compare\" ({card['surface_id']}, revision 1)\n"
                'action: "pick_option"\ncontext: {"option":["B"]}'}]
    fixture = load("actions/follow_up_ok.json")
    assert set(response["result"]) == set(fixture["response"]["result"])
    assert submitted.calls[0]["text"].splitlines()[0] == fixture["hidden_turn"]["text"].splitlines()[0]


def test_a_retried_request_id_takes_effect_once_and_both_replies_match(gw, submitted):
    card = gw.render()

    first = _act(gw, card["surface_id"])
    gw.render(tool_call_id="call_2", title="Changed since")  # the surface moves on to revision 2
    retried = _act(gw, card["surface_id"])  # the same request, still naming revision 1

    assert first["result"] == retried["result"]  # the same turn id included
    assert (first["result"]["kind"], first["result"]["revision"], first["result"]["queued"]) == ("follow_up", 1, False)
    assert len(submitted.calls) == 1
    assert _act(gw, card["surface_id"], request_id="req-2")["error"]["data"] == {
        "reason": "stale_revision", "revision": 2}


@pytest.mark.parametrize("reason, over", [
    ("stale_revision", {"revision": 7}),
    ("unknown_action", {"action": "delete_everything"}),
    ("too_large", {"context": {"notes": "n" * 20000}}),
])
def test_refusals_carry_their_reason_and_start_no_turn(gw, submitted, reason, over):
    card = gw.render()
    fixture = load(f"actions/refusal_{reason}.json")["response"]["error"]

    error = _act(gw, card["surface_id"], **over)["error"]

    assert (error["code"], error["message"], error["data"]["reason"]) == (
        fixture["code"], fixture["message"], reason)
    assert set(error["data"]) == set(fixture["data"])
    assert error["data"].get("revision", 1) == 1 and error["data"].get("limit", 16384) == 16384
    assert submitted.calls == []
    assert _act(gw, card["surface_id"])["result"]["kind"] == "follow_up"  # a refusal does not burn the request id


def test_a_removed_surface_takes_no_action(gw, submitted):
    card = gw.render()
    server._surface_set_status("ui-1", card["surface_id"], "removed")

    error = _act(gw, card["surface_id"], revision=2)["error"]

    assert error == {**load("actions/refusal_not_actionable.json")["response"]["error"]}
    assert submitted.calls == []


def test_busy_when_the_session_refuses_the_prompt_and_the_request_can_be_retried(gw, submitted):
    card = gw.render()
    submitted.answer.clear()
    submitted.answer["error"] = {"code": 5035, "message": "backend is retiring; reconnect to continue"}

    error = _act(gw, card["surface_id"])["error"]

    assert error == load("actions/refusal_busy.json")["response"]["error"]
    submitted.answer.clear()
    submitted.answer["result"] = {"status": "queued"}
    accepted = _act(gw, card["surface_id"])["result"]
    assert (accepted["kind"], accepted["revision"], accepted["queued"]) == ("follow_up", 1, True)
    assert len(submitted.calls) == 2


@pytest.mark.parametrize("over", [{"revision": "1"}, {"revision": True}, {"context": ["x"]}, {"request_id": ""},
                                  {"action": ""}, {"surface_id": ""}, {"request_id": "r" * 129}])
def test_malformed_action_params_answer_4000(gw, submitted, over):
    card = gw.render()
    assert _act(gw, card["surface_id"], **over)["error"]["code"] == 4000
    assert gw.call("ui.surface.action", surface_id=card["surface_id"], revision=1, action="pick_option",
                   request_id="r", context={}, extra=True)["error"]["code"] == 4000
    assert submitted.calls == []


class _ImmediateThread:
    def __init__(self, target=None, daemon=None, **_kw):
        self._target = target

    def start(self):
        self._target()


def test_the_follow_up_runs_as_a_real_hidden_turn(gw, monkeypatch):
    """End to end through the real ``prompt.submit``: the agent is run with the labelled block as its
    prompt, and the turn's user row is stored hidden, so no client paints it."""
    card = gw.render()
    runs: list = []

    class _Agent:
        session_id = "chat"
        _cached_system_prompt = ""

        def run_conversation(self, prompt, persist_user_display_kind=None, **kw):
            runs.append((prompt, persist_user_display_kind))
            return {"final_response": "Going with B.", "completed": True,
                    "messages": [{"role": "assistant", "content": "Going with B."}]}

    monkeypatch.setattr(server, "make_stream_renderer", lambda cols: None)
    monkeypatch.setattr(server, "render_message", lambda raw, cols: None)
    monkeypatch.setattr(server, "_sync_session_key_after_compress", lambda *a, **kw: None)
    monkeypatch.setattr(server.threading, "Thread", _ImmediateThread)
    gw.sessions["ui-1"].update(agent=_Agent(), image_counter=0, cols=80, slash_worker=None, show_reasoning=False,
                               tool_progress_mode="all", pending_title=None)

    response = _act(gw, card["surface_id"])

    assert (response["result"]["kind"], response["result"]["revision"]) == ("follow_up", 1)
    (prompt, display_kind), = runs
    assert display_kind == "hidden"
    assert str(prompt).splitlines()[:4] == [
        "[surface action]", actions.UNTRUSTED_NOTE,
        f"surface: \"option_compare\" ({card['surface_id']}, revision 1)", 'action: "pick_option"']
    assert "message.complete" in [event for event, _sid, _payload in gw.emitted]


# ── diagnostics ─────────────────────────────────────────────────────────────
def test_no_payload_context_or_fallback_text_reaches_a_log_record(gw, submitted, caplog):
    secret_payload, secret_fallback, secret_context = "PAYLOAD-MARKER-7731", "FALLBACK-MARKER-4410", "CONTEXT-MARKER-9925"
    source = f'$/note = "{secret_payload}"\nroot = Button(Text("{secret_payload}"), action=Event("go", {{n: $/note}}))'
    with caplog.at_level(logging.DEBUG):
        gw.advertise()
        server._surface_session_toolsets("ui-1", ["file"], None)
        refused = gw.render({"name": "secret_card", "title": secret_payload, "fallback_text": secret_fallback,
                             "a2ui": f'root = ComponentMarker5512("{secret_payload}")'}, data=json.dumps({"k": secret_payload}))
        card = gw.render({"name": "secret_card", "title": secret_payload, "fallback_text": secret_fallback,
                          "a2ui": source}, data=json.dumps({"k": secret_payload}))
        gw.call("ui.surface.get", surface_id=card["surface_id"])
        gw.call("ui.surface.get", surface_id="s_ffffffffffff")
        gw.call("ui.surface.list")
        _act(gw, card["surface_id"], action="go", context={"n": secret_context})
        _act(gw, card["surface_id"], action="go", request_id="req-2", revision=5, context={"n": secret_context})
        _act(gw, card["surface_id"], action=secret_context, request_id="req-3", context={"n": secret_context})
        server._surface_set_status("ui-1", card["surface_id"], "removed")

    assert refused["reason"] == "unknown_component" and "ComponentMarker5512" in refused["error"]  # the MODEL is told
    lines = [r.getMessage() for r in caplog.records if r.name == "ui_surfaces"]
    events = [line.split()[1] for line in lines]
    assert events == ["negotiated", "toolset", "render_refused", "rendered", "read", "read", "action", "action",
                      "action", "status"]
    assert lines[2] == "ui_surface render_refused session_id=ui-1 name=secret_card renderer=a2ui reason=unknown_component"
    assert f"surface_id={card['surface_id']}" in lines[3] and "reason=drawn" in lines[3]
    assert "reason=unknown_surface" in lines[5]
    assert f"surface_id={card['surface_id']} name=secret_card revision=1 action=go request_id=req-1 reason=follow_up" in lines[6]
    assert "action=go request_id=req-2 reason=stale_revision" in lines[7]
    assert lines[8].endswith("revision=1 request_id=req-3 reason=unknown_action")  # an undefined action is not named
    everything = "\n".join(f"{r.getMessage()} {r.args!r} {r.__dict__!r}" for r in caplog.records)
    for marker in (secret_payload, secret_fallback, secret_context, "ComponentMarker5512"):
        assert marker not in everything
