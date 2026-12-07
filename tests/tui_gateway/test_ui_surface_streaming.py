"""Streamed surface parts over the shared JSON-RPC surface (openspec surface-streaming, tasks 2.2-2.4; docs
ui-surfaces.md §3 "Streamed parts").

Real dispatch, a real SessionDB, the real validator, store, SDK stream and tools; the provider is played
by feeding argument fragments to the session agent's listener, as the stream consumers do. No model and no
socket: every connect fails the test.
"""

import json
import socket
import threading
from types import SimpleNamespace

import pytest

from hermes_state import SessionDB
from tui_gateway import server
from ui_surfaces import a2ui, asks, streaming
from ui_surfaces.store import SurfaceStore

HERMES = a2ui.HERMES_CATALOG_ID
SURFACES = {"schema": 1, "renderers": {"a2ui": {"versions": ["1.0"], "catalogs": [HERMES]}},
            "max_payload_bytes": 262144}
STREAMING = {**SURFACES, "capabilities": ["ui.surface.stream"]}
CARD = {"name": "plans", "title": "Plans", "fallback_text": "Three plans; self-hosted is cheapest.",
        "a2ui": 'root = Card(Column([title, rows]))\ntitle = Text("Plans compared")\nrows = Column([r1, r2, r3])\n'
                'r1 = Text("Managed: $1,900 a month")\nr2 = Text("Self-hosted: $1,240 a month")\n'
                'r3 = Text("Hybrid: $1,500 a month")'}
FORM = {"name": "signup", "title": "Sign up", "fallback_text": "Your name, then Continue.",
        "a2ui": 'root = Card(Column([name, go]))\n$/name = ""\nname = TextField("Name", $/name)\n'
                'go = Button(Text("Continue"), "primary", Event("submit", {name: $/name}))'}


@pytest.fixture(autouse=True)
def _no_sockets(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("a streaming test opened a socket")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


class _Transport:
    def __init__(self) -> None:
        self.frames: list = []

    def write(self, frame) -> bool:
        self.frames.append(frame)
        return True

    def events(self, kind=None):
        return [(f["params"]["type"], f["params"]["payload"]) for f in self.frames
                if f.get("method") == "event" and kind in (None, f["params"]["type"])]


def _agent(**over):
    return SimpleNamespace(**{"provider": "openai-codex", "base_url": "https://chatgpt.example.invalid/backend-api/codex",
                              "api_mode": "codex_responses", "requested_provider": "", "_disable_streaming": False,
                              **over})


@pytest.fixture
def gw(monkeypatch, tmp_path):
    db = SessionDB(db_path=tmp_path / "state.db")
    db.create_session("chat", source="desktop")
    monkeypatch.setattr(server, "_get_db", lambda: db)
    phone = _Transport()
    agent = _agent()
    record = {"session_key": "chat", "history": [], "history_lock": threading.RLock(), "history_version": 0,
              "transport": phone, "agent": agent, "running": False, "attached_images": []}
    sessions = {"ui-1": record}
    monkeypatch.setattr(server, "_sessions", sessions)
    emitted: list = []
    monkeypatch.setattr(server, "_emit", lambda event, sid, payload=None: emitted.append((event, sid, payload)))
    monkeypatch.setattr(streaming, "BATCH_SECONDS", 0.0)  # every fragment that completes a message is sent
    server._surface_attach_stream_listener("ui-1", agent, ["file", "ui_surfaces"])

    def advertise(transport=phone, surfaces=STREAMING):
        return server.dispatch({"id": 1, "method": "client.capabilities", "params": {"surfaces": surfaces}},
                               transport=transport)

    def write(args=CARD, call_id="call_1", tool="ui_render", size=6, upto=None):
        """The provider streams the call's arguments (all but the last *upto* characters)."""
        raw = json.dumps(args)
        raw = raw[:len(raw) - upto] if upto else raw
        agent.tool_args_listener.begin()
        for i in range(0, len(raw), size):
            agent.tool_args_listener.fragment(call_id, tool, raw[i:i + size])

    def tool(function, args, tool_call_id="call_1"):
        from tools.approval_context import reset_current_observability_context, set_current_observability_context
        tokens = server._set_session_context("chat", ui_session_id="ui-1")
        ids = set_current_observability_context(tool_call_id=tool_call_id)
        try:
            return json.loads(function(args))
        finally:
            reset_current_observability_context(ids)
            server._clear_session_context(tokens)

    def render(args=CARD, tool_call_id="call_1"):
        from tools.ui_render_tool import ui_render_tool
        return tool(ui_render_tool, args, tool_call_id)

    def snapshots():
        return [payload["surface"] for event, _sid, payload in emitted if event == "ui.surface.snapshot"]

    advertise()
    yield SimpleNamespace(db=db, record=record, phone=phone, agent=agent, emitted=emitted, advertise=advertise,
                          write=write, render=render, tool=tool, snapshots=snapshots, store=SurfaceStore(db))
    db.close()


def _check(kind, payload):
    server._contracts.check_payload(kind, payload)


# ── stream, then commit ─────────────────────────────────────────────────────

def test_a_card_streams_before_its_call_ends_and_the_snapshot_commits_the_pending_revision(gw):
    gw.write()
    parts = [payload for _kind, payload in gw.phone.events("ui.surface.stream")]

    assert len(parts) > 3 and gw.snapshots() == []  # drawn while the model was still writing
    assert [part["seq"] for part in parts] == list(range(len(parts)))
    assert {part["revision"] for part in parts} == {1}
    for part in parts:
        _check("ui.surface.stream", part)
    assert all("seq" not in f["params"] for f in gw.phone.frames)  # not in the replay ring

    result = gw.render()

    (snapshot,) = gw.snapshots()
    assert (snapshot["surface_id"], snapshot["revision"]) == (parts[0]["surface_id"], 1) == (
        result["surface_id"], result["revision"])
    assert snapshot["status"] == "ready"
    assert gw.phone.events("ui.surface.stream_abort") == []
    # History holds the committed revision only: the parts made no revision of their own.
    stored = gw.store.find_by_name("chat", "plans")
    assert stored.revision == 1 and stored.payload == snapshot["payload"]


def test_an_update_streams_as_the_next_revision_of_the_same_surface(gw):
    first = gw.render()  # not streamed: a call that arrives whole
    gw.write(dict(CARD, a2ui=CARD["a2ui"].replace("1,240", "1,180")), call_id="call_2")
    parts = [payload for _kind, payload in gw.phone.events("ui.surface.stream")]

    assert parts and {(p["surface_id"], p["revision"]) for p in parts} == {(first["surface_id"], 2)}
    assert gw.render(dict(CARD, a2ui=CARD["a2ui"].replace("1,240", "1,180")), "call_2")["revision"] == 2
    assert gw.snapshots()[-1]["revision"] == 2 and gw.phone.events("ui.surface.stream_abort") == []


def test_a_call_that_runs_under_another_id_still_commits_its_stream(gw):
    gw.write(call_id="streamed_id")
    gw.render(tool_call_id="executed_id")
    assert gw.phone.events("ui.surface.stream") and gw.phone.events("ui.surface.stream_abort") == []
    assert gw.snapshots()[0]["surface_id"] == gw.phone.events("ui.surface.stream")[0][1]["surface_id"]


# ── withdraw ────────────────────────────────────────────────────────────────

def test_a_completed_payload_that_fails_validation_withdraws_the_streamed_rows(gw):
    broken = dict(CARD, a2ui=CARD["a2ui"].replace("rows = Column([r1, r2, r3])", "rows = Column([r1, r2, r3, r4])"))
    gw.write(broken)
    parts = gw.phone.events("ui.surface.stream")
    assert parts

    result = gw.render(broken)

    assert "error" in result  # the model gets the validation error to correct
    ((_kind, abort),) = gw.phone.events("ui.surface.stream_abort")
    _check("ui.surface.stream_abort", abort)
    assert abort == {"surface_id": parts[0][1]["surface_id"], "revision": 1, "reason": "invalid"}
    assert gw.snapshots() == [] and gw.store.find_by_name("chat", "plans") is None  # nothing stored


def test_a_tool_error_withdraws_the_stream(gw, monkeypatch):
    from ui_surfaces import service
    gw.write()
    monkeypatch.setattr(service, "render", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("disk full")))
    with pytest.raises(RuntimeError):
        gw.render()
    assert [p["reason"] for _k, p in gw.phone.events("ui.surface.stream_abort")] == ["error"]


def test_a_turn_stopped_mid_stream_withdraws_the_card_and_stores_nothing(gw):
    gw.write(upto=40)  # the owner stops the turn while the card is still being written
    assert gw.phone.events("ui.surface.stream")

    server._surface_stream_end_turn("ui-1", gw.record)

    assert [p["reason"] for _k, p in gw.phone.events("ui.surface.stream_abort")] == ["stopped"]
    assert gw.store.list_for("chat") == [] and gw.snapshots() == []
    server._surface_stream_end_turn("ui-1", gw.record)  # a second end sends nothing more
    assert len(gw.phone.events("ui.surface.stream_abort")) == 1


def test_a_dropped_or_retried_model_response_withdraws_what_it_streamed(gw):
    gw.write(upto=40, call_id="call_dropped")
    gw.write(call_id="call_retry")  # the retry's begin() withdraws the dropped attempt's card first

    aborts = [p for _k, p in gw.phone.events("ui.surface.stream_abort")]
    assert [a["reason"] for a in aborts] == ["retried"]
    gw.render(tool_call_id="call_retry")
    assert len(gw.snapshots()) == 1 and len(gw.phone.events("ui.surface.stream_abort")) == 1


def test_a_local_model_refusal_withdraws_the_stream(gw, monkeypatch):
    import agent.inference_locality as locality
    gw.write()
    monkeypatch.setattr(locality, "agent_is_local", lambda agent, **_k: True)
    result = gw.render()
    assert result.get("reason") == "local_model"
    assert [p["reason"] for _k, p in gw.phone.events("ui.surface.stream_abort")] == ["invalid"]


# ── negotiation and fallback ────────────────────────────────────────────────

def test_an_older_viewer_gets_no_stream_events_only_the_snapshot(gw):
    gw.advertise(surfaces=SURFACES)  # draws surfaces, never advertised ui.surface.stream

    gw.write()
    gw.render()

    assert gw.phone.events("ui.surface.stream") == [] and gw.phone.events("ui.surface.stream_abort") == []
    assert len(gw.snapshots()) == 1


def test_only_viewers_that_advertised_streaming_are_sent_parts(gw):
    old, new = _Transport(), _Transport()
    gw.record["transport"] = server.FanoutTransport(old, new)
    gw.advertise(old, SURFACES)
    gw.advertise(new, STREAMING)
    assert server._surface_stream_viewers(gw.record) == [new]


def test_a_provider_that_delivers_the_call_whole_falls_back_to_the_snapshot(gw):
    gw.write(size=1_000_000)  # an unpatched Claude subscription plugin: the whole call in one chunk
    gw.render()
    assert gw.phone.events("ui.surface.stream") == [] and len(gw.snapshots()) == 1


@pytest.mark.parametrize("agent, offered", [
    (_agent(tool_args_listener=object()), True),
    (_agent(tool_args_listener=None), False),
    (_agent(tool_args_listener=object(), _disable_streaming=True), False),
    (_agent(tool_args_listener=object(), api_mode="antigravity_acp"), False),
    # A provider that runs as a local process must say its client streams tool arguments.
    (_agent(tool_args_listener=object(), base_url="process://claude-subscription-directsdk-experimental",
            client=SimpleNamespace()), False),
    (_agent(tool_args_listener=object(), base_url="process://claude-subscription-directsdk-experimental",
            client=SimpleNamespace(streams_tool_arguments=True)), True),
    (None, False),
])
def test_session_info_lists_ui_surface_stream_only_for_a_streaming_provider_path(agent, offered):
    assert (server._surface_stream_capabilities(agent) == ("ui.surface.stream",)) is offered
    info = server._session_info(agent, {"session_key": "", "agent": agent})
    assert ("ui.surface.stream" in info["capabilities"]) is offered


def test_a_session_without_the_capability_streams_nothing(gw):
    gw.agent.client = SimpleNamespace()
    gw.agent.base_url = "process://claude-subscription-directsdk-experimental"
    gw.write()
    assert gw.phone.events("ui.surface.stream") == []
    gw.render()
    assert len(gw.snapshots()) == 1


def test_the_listener_is_attached_only_to_an_agent_built_with_the_surface_tools():
    built_with, built_without = _agent(), _agent()
    server._surface_attach_stream_listener("ui-9", built_with, ["file", "ui_surfaces"])
    server._surface_attach_stream_listener("ui-9", built_without, ["file"])
    assert callable(built_with.tool_args_listener.fragment) and built_without.tool_args_listener is None


def test_the_client_advertisement_keeps_its_capabilities(gw):
    from ui_surfaces import capabilities
    assert capabilities.advertised(gw.phone).capabilities == ("ui.surface.stream",)
    gw.advertise(surfaces={**SURFACES, "capabilities": ["ui.surface.stream", "later.feature"]})
    assert capabilities.advertised(gw.phone).capabilities == ("ui.surface.stream", "later.feature")


# ── ui_ask ──────────────────────────────────────────────────────────────────

def test_a_form_streams_and_its_waiting_snapshot_commits_it(gw):
    from tools.ui_ask_tool import ui_ask_tool
    gw.write(FORM, call_id="call_ask", tool="ui_ask")
    parts = [p for _k, p in gw.phone.events("ui.surface.stream")]
    assert parts

    box: dict = {}
    thread = threading.Thread(target=lambda: box.update(result=gw.tool(
        ui_ask_tool, dict(FORM, timeout_seconds=0.3), "call_ask")), daemon=True)
    thread.start()
    thread.join(10)
    assert not thread.is_alive()

    (snapshot, *_rest) = gw.snapshots()
    assert (snapshot["surface_id"], snapshot["revision"], snapshot["status"]) == (
        parts[0]["surface_id"], 1, "waiting")
    assert gw.phone.events("ui.surface.stream_abort") == []
    assert box["result"]["answered"] is False and asks._open == {}
