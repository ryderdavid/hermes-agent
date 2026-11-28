"""Canvas surfaces over the shared JSON-RPC surface (docs/ui-surfaces.md, part "Canvas").

Real dispatch, a real SessionDB, the real operation path and image store; only the socket and the model
are replaced. Covers the toolset decision, ``canvas_edit`` and ``ui.canvas.apply`` on one path, the
events each sends, the conflict path, images, facts for every card kind, watching, and that editing a
card never touches what it points at.
"""

import base64
import json
import logging
import threading
import time
from types import SimpleNamespace

import pytest

from hermes_state import SessionDB
from tests.waiting import wait_until
from tui_gateway import server
from ui_surfaces import a2ui
from ui_surfaces.store import SurfaceStore

CANVAS = {"schema": 1, "renderers": {"a2ui": {"versions": ["1.0"], "catalogs": [a2ui.HERMES_CATALOG_ID]},
                                     "canvas": {"versions": ["1"]}}}
A2UI_ONLY = {"schema": 1, "renderers": {"a2ui": {"versions": ["1.0"], "catalogs": [a2ui.HERMES_CATALOG_ID]}}}
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
SVG = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'


def node(element_id, **over):
    return {"id": element_id, "kind": "node", "label": element_id.upper(), "x": 0, "y": 0, "w": 10, "h": 10, **over}


def card(element_id, kind, ref):
    return {"id": element_id, "kind": "card", "label": "", "x": 0, "y": 0, "w": 10, "h": 10,
            "ref": {"kind": kind, "id": ref}}


START = [{"op": "create", "element": node("a")}, {"op": "create", "element": node("b")},
         {"op": "connect", "id": "e1", "source": "a", "target": "b"}]


class _Transport:
    def __init__(self) -> None:
        self.frames: list = []

    def write(self, frame) -> bool:
        self.frames.append(frame)
        return True


@pytest.fixture
def gw(monkeypatch, tmp_path):
    """Two live sessions on two stored conversations: ``ui-1`` → ``chat`` and ``ui-2`` → ``other``."""
    db = SessionDB(db_path=tmp_path / "state.db")
    for key in ("chat", "other"):
        db.create_session(key, source="desktop")
    monkeypatch.setattr(server, "_get_db", lambda: db)
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setenv("TERMINAL_ENV", "local")
    phone, other = _Transport(), _Transport()

    def record(key, transport):
        return {"session_key": key, "history": [], "history_lock": threading.RLock(), "history_version": 0,
                "transport": transport, "agent": None, "running": False, "attached_images": [], "cwd": str(work)}
    sessions = {"ui-1": record("chat", phone), "ui-2": record("other", other)}
    monkeypatch.setattr(server, "_sessions", sessions)
    emitted: list = []
    monkeypatch.setattr(server, "_emit", lambda event, sid, payload=None: emitted.append((event, sid, payload)))
    for state in (server._canvas_watchers, server._canvas_sent, server._canvas_thread_results):
        state.clear()
    server._canvas_state["book"] = None

    def call(method, *, session_id="ui-1", via=None, **params):
        return server.dispatch({"id": 1, "method": method, "params": {"session_id": session_id, **params}},
                               transport=via or sessions[session_id]["transport"])

    def advertise(transport=phone, surfaces=CANVAS):
        return server.dispatch({"id": 1, "method": "client.capabilities", "params": {"surfaces": surfaces}},
                               transport=transport)

    def edit(ops=START, *, session_id="ui-1", tool_call_id="call_1", surface="plan", **over):
        """One ``canvas_edit`` tool call inside a turn of *session_id*, then the row flush a real turn does."""
        from tools.approval_context import reset_current_observability_context, set_current_observability_context
        from tools.canvas_edit_tool import canvas_edit_tool
        key = sessions[session_id]["session_key"]
        args = {"surface": surface, "ops": ops if isinstance(ops, str) else json.dumps(ops), **over}
        if "base_revision" not in over and SurfaceStore(db).find_by_name(key, surface) is None:
            args = {"title": "Release plan", "fallback_text": "The release plan.", **args}
        tokens = server._set_session_context(key, ui_session_id=session_id)
        ids = set_current_observability_context(tool_call_id=tool_call_id or "")
        try:
            result = json.loads(canvas_edit_tool(args))
        finally:
            reset_current_observability_context(ids)
            server._clear_session_context(tokens)
        if tool_call_id and "error" not in result and not db.tool_result_row_ids(key, tool_call_id):
            db.append_message(key, "assistant", "", tool_calls=[
                {"id": tool_call_id, "type": "function", "function": {"name": "canvas_edit", "arguments": "{}"}}])
            db.append_message(key, "tool", json.dumps(result), tool_name="canvas_edit", tool_call_id=tool_call_id)
            server._on_tool_progress(session_id, "tool.completed", "canvas_edit", None, None, result=json.dumps(result))
        return result

    def apply(ops, base_revision, *, surface_id=None, request_id=None, **over):
        surface_id = surface_id or SurfaceStore(db).find_by_name("chat", "plan").surface_id
        return call("ui.canvas.apply", surface_id=surface_id, base_revision=base_revision, ops=ops,
                    request_id=request_id or f"r-{time.monotonic_ns()}", **over)

    def events(kind):
        for event, _sid, payload in emitted:
            server._contracts.check_payload(event, payload)
        return [payload for event, _sid, payload in emitted if event == kind]

    yield SimpleNamespace(db=db, sessions=sessions, phone=phone, other=other, emitted=emitted, call=call, work=work,
                          advertise=advertise, edit=edit, apply=apply, events=events, store=SurfaceStore(db))
    for state in (server._canvas_watchers, server._canvas_sent, server._canvas_thread_results):
        state.clear()
    server._canvas_wake.set()
    db.close()


def document(gw, name="plan", key="chat") -> dict:
    return gw.store.find_by_name(key, name).payload["document"]


# ── capability and toolset ──────────────────────────────────────────────────
def test_session_info_advertises_ui_canvas_and_everything_it_names_is_served(gw):
    from tui_gateway.contracts.registry import EVENTS, METHODS
    for info in (server._session_info(None, gw.sessions["ui-1"]), server._lazy_info_route(gw.sessions["ui-1"], {})):
        assert {"ui.surfaces", "ui.a2ui", "ui.canvas"} <= set(info["capabilities"])
    for name in ("ui.canvas.apply", "ui.canvas.image.put", "ui.canvas.image.get", "ui.canvas.watch", "ui.canvas.unwatch"):
        assert name in METHODS and name in server._methods
    assert {"ui.canvas.facts", "ui.canvas.hint", "ui.surface.patch"} <= set(EVENTS)


def test_canvas_edit_is_offered_only_where_a_viewer_advertised_the_canvas_renderer(gw):
    from toolsets import spelled_unrestricted
    gw.advertise(surfaces=A2UI_ONLY)
    assert server._surface_session_toolsets("ui-1", ["file"], None) == (["file", "ui_surfaces"], None)
    unrestricted = [*spelled_unrestricted(), "ui_surfaces"]  # None, spelled out for a viewer that draws
    assert server._surface_session_toolsets("ui-1", None, None) == (unrestricted, None)

    gw.advertise()  # the same connection now draws canvases too

    assert server._surface_session_toolsets("ui-1", ["file"], None) == (["file", "ui_surfaces", "ui_canvas"], None)
    assert server._surface_session_toolsets("ui-1", None, None) == ([*unrestricted, "ui_canvas"], None)
    assert server._surface_session_toolsets("ui-2", ["file", "ui_canvas"], None) == (["file"], None)
    gw.advertise(surfaces={"schema": 1, "renderers": {"canvas": {"versions": ["2"]}}})  # a version not served
    assert server._surface_session_toolsets("ui-1", ["file"], None) == (["file", "ui_surfaces"], None)


def test_the_tool_is_in_the_agents_tool_list_exactly_when_its_toolset_is(gw):
    import model_tools
    from tools.tool_search import is_deferrable_tool_name
    from toolsets import _HERMES_CORE_TOOLS, TOOLSETS, VIEWER_NEGOTIATED_TOOLSETS

    def names(**kw):
        return {d["function"]["name"] for d in model_tools.get_tool_definitions(quiet_mode=True, **kw)}

    assert {"canvas_edit", "ui_render"} <= names(enabled_toolsets=["file", "ui_surfaces", "ui_canvas"])
    assert "canvas_edit" not in names(enabled_toolsets=["file", "ui_surfaces"])
    assert "canvas_edit" not in names(enabled_toolsets=None, disabled_toolsets=["ui_canvas"])
    assert "canvas_edit" not in _HERMES_CORE_TOOLS and "ui_canvas" in VIEWER_NEGOTIATED_TOOLSETS
    assert [name for name, spec in TOOLSETS.items() if "canvas_edit" in spec["tools"]] == ["ui_canvas"]
    assert not is_deferrable_tool_name("canvas_edit")
    schema = next(d for d in model_tools.get_tool_definitions(enabled_toolsets=["ui_canvas"], quiet_mode=True)
                  if d["function"]["name"] == "canvas_edit")["function"]["parameters"]
    assert {key: spec["type"] for key, spec in schema["properties"].items()} == {
        "surface": "string", "ops": "string", "base_revision": "integer", "title": "string", "fallback_text": "string"}


def test_a_tool_refresh_keeps_the_build_time_decision_for_both_toolsets(gw):
    built = SimpleNamespace(enabled_toolsets=["file", "ui_surfaces", "ui_canvas"], disabled_toolsets=None)
    cards_only = SimpleNamespace(enabled_toolsets=["file", "ui_surfaces"], disabled_toolsets=None)

    assert server._carry_surface_toolset(built, ["file"], None) == (["file", "ui_surfaces", "ui_canvas"], None)
    gw.advertise()
    assert server._carry_surface_toolset(cards_only, ["file"], None) == (["file", "ui_surfaces"], None)


# ── the agent's tool ────────────────────────────────────────────────────────
def test_canvas_edit_on_a_new_name_creates_the_canvas_and_sends_a_snapshot(gw):
    gw.advertise()

    result = gw.edit()

    surface = gw.store.find_by_name("chat", "plan")
    assert result == {"surface_id": surface.surface_id, "name": "plan", "revision": 1, "viewer_can_draw": True,
                      "elements": 3, "message": result["message"]}
    assert "created; it is at revision 1" in result["message"] and "drawing it" in result["message"]
    (snapshot,) = gw.events("ui.surface.snapshot")
    envelope = snapshot["surface"]
    assert (envelope["renderer"], envelope["renderer_version"], envelope["revision"]) == ("canvas", "1", 1)
    assert envelope["payload"] == {"document": document(gw), "facts": {}}
    assert "catalog_id" not in envelope and envelope["actions"] == ["ask_about", "start_thread"]
    (row_id,) = gw.db.tool_result_row_ids("chat", "call_1")
    row = next(m for m in gw.db.get_messages("chat") if m["id"] == row_id)
    assert row["display_kind"] == "ui_surface" and row["display_metadata"]["renderer"] == "canvas"
    assert gw.call("ui.surface.get", surface_id=surface.surface_id)["result"]["surface"]["message_id"] == str(row_id)
    listed = gw.call("ui.surface.list")["result"]["surfaces"]
    assert [(s["name"], s["renderer"]) for s in listed] == [("plan", "canvas")] and "payload" not in listed[0]


def test_canvas_edit_without_a_capable_viewer_still_stores_and_says_so(gw):
    result = gw.edit()

    assert result["viewer_can_draw"] is False and "sees only your text" in result["message"]
    assert gw.store.find_by_name("chat", "plan").revision == 1


@pytest.mark.parametrize("over, reason", [
    ({"ops": "[{nope"}, "malformed_json"), ({"ops": '{"op": "create"}'}, "malformed_json"),
    ({"title": ""}, "invalid_title"), ({"fallback_text": ""}, "missing_fallback"),
    ({"surface": "Bad Name"}, "invalid_name"), ({"base_revision": "soon"}, "invalid_base_revision"),
    ({"ops": json.dumps([{"op": "delete", "id": "zz"}])}, "unknown_element"),
    ({"ops": json.dumps([{"op": "create", "element": node("a")}] * 2)}, "duplicate_element"),
    ({"ops": json.dumps([{"op": "explode"}])}, "invalid_op"),
    ({"ops": json.dumps([{"op": "select", "ids": []}] * 201)}, "limit_exceeded"),
])
def test_a_refused_call_is_a_tool_error_with_its_reason_and_stores_and_sends_nothing(gw, over, reason):
    result = gw.edit(**over)

    assert result["reason"] == reason and "error" in result
    assert gw.store.list_for("chat") == [] and gw.emitted == []


def test_the_tool_refuses_outside_a_gateway_turn_and_in_a_background_thread(gw):
    from agent.delegation_context import delegated_child_context
    from tools.canvas_edit_tool import canvas_edit_tool
    args = {"surface": "plan", "title": "T", "fallback_text": "F", "ops": "[]"}

    assert "cannot show a canvas" in json.loads(canvas_edit_tool(args))["error"]
    with delegated_child_context("chat"):
        assert "background thread" in json.loads(canvas_edit_tool(args))["error"]
    assert gw.store.list_for("chat") == []


def test_an_empty_batch_reads_the_canvas_without_changing_it(gw):
    gw.edit()
    gw.emitted.clear()

    read = gw.edit("[]", tool_call_id="call_2")

    assert read["revision"] == 1 and read["document"] == document(gw) and read["facts"] == {}
    assert "nothing was changed" in read["message"] and gw.emitted == []


# ── the app's RPC, and both on one path ─────────────────────────────────────
def test_the_apps_edit_is_published_as_a_patch_with_ops_to_every_client_including_the_sender(gw):
    gw.edit()
    gw.emitted.clear()

    response = gw.apply([{"op": "update", "id": "a", "patch": {"x": 40}}, {"op": "create", "element": {
        "id": "n", "kind": "note", "x": 0, "y": 0, "w": 5, "h": 5}}], 1)

    assert response["result"] == {"revision": 2}
    surface = gw.store.find_by_name("chat", "plan")
    assert gw.emitted == [("ui.surface.patch", "ui-1", {
        "surface_id": surface.surface_id, "base_revision": 1, "revision": 2,
        "ops": [{"op": "update", "id": "a", "patch": {"x": 40}},
                {"op": "create", "element": {"id": "n", "kind": "note", "x": 0, "y": 0, "w": 5, "h": 5, "label": ""}}],
        "updated_at": surface.updated_at,
        "fallback_text": 'Canvas "Release plan": 2 nodes, 1 note, 1 edge. Labels: A; B.'})]
    gw.events("ui.surface.patch")  # validates against the declared payload
    assert document(gw)["elements"][0]["x"] == 40


def test_a_page_saves_its_engine_data_with_an_operation_and_reads_it_back_unchanged(gw):
    gw.edit()
    surface_id = gw.store.find_by_name("chat", "plan").surface_id
    gw.emitted.clear()
    mine = {"engine": "page-engine", "version": "2.4", "data": {"order": ["b", "a"], "viewport": {"zoom": 0.75}}}

    saved = gw.apply([{"op": "set_engine_data", "engine_data": mine}], 1, request_id="req-engine")

    assert saved["result"] == {"revision": 2}
    (patch,) = gw.events("ui.surface.patch")
    stored = gw.store.get("chat", surface_id)
    assert patch == {"surface_id": surface_id, "base_revision": 1, "revision": 2,
                     "ops": [{"op": "set_engine_data", "engine_data": mine}],
                     "updated_at": stored.updated_at, "fallback_text": stored.fallback_text}
    got = gw.call("ui.surface.get", surface_id=surface_id)["result"]["surface"]
    assert json.dumps(got["payload"]["document"]["engine_data"]) == json.dumps(mine)  # key order and values kept
    assert len(got["payload"]["document"]["elements"]) == len(document(gw)["elements"])
    # The agent's next edit leaves it alone; null removes it; anything but an object or null is refused.
    gw.edit(json.dumps([{"op": "update", "id": "a", "patch": {"x": 9}}]), base_revision=2, tool_call_id="call_2")
    assert document(gw)["engine_data"] == mine
    refused = gw.apply([{"op": "set_engine_data", "engine_data": "layout"}], 3)
    assert refused["error"]["data"]["reason"] == "invalid_op" and refused["error"]["data"]["index"] == 0
    assert gw.apply([{"op": "set_engine_data", "engine_data": None}], 3)["result"] == {"revision": 4}
    assert "engine_data" not in document(gw)


def test_agent_and_app_edits_interleave_on_one_revision_line(gw):
    gw.advertise()
    assert gw.edit()["revision"] == 1
    assert gw.apply([{"op": "create", "element": node("c")}], 1)["result"] == {"revision": 2}
    agent = gw.edit([{"op": "connect", "id": "e2", "source": "b", "target": "c"}], tool_call_id="call_2", base_revision=2)
    assert agent["revision"] == 3 and "edited (1 operations applied)" in agent["message"]
    assert gw.apply([{"op": "update", "id": "c", "patch": {"label": "Ship"}}], 3)["result"] == {"revision": 4}
    assert gw.edit([{"op": "delete", "id": "a"}], tool_call_id="call_3", base_revision=4)["revision"] == 5

    assert [e["id"] for e in document(gw)["elements"]] == ["b", "c", "e2"]
    assert document(gw)["elements"][1]["label"] == "Ship"
    patches = gw.events("ui.surface.patch")
    assert [(p["base_revision"], p["revision"]) for p in patches] == [(1, 2), (2, 3), (3, 4), (4, 5)]
    assert patches[1]["ops"] == [{"op": "connect", "id": "e2", "source": "b", "target": "c", "label": ""}]
    assert len(gw.events("ui.surface.snapshot")) == 1  # only the creation is a snapshot
    surface = gw.store.find_by_name("chat", "plan")
    assert gw.store.revisions("chat", surface.surface_id) == [1, 2, 3, 4, 5]
    row = next(m for m in gw.db.get_messages("chat") if m.get("tool_call_id") == "call_1" and m["role"] == "tool")
    assert row["display_metadata"]["revision"] == 5  # the transcript row follows app edits too
    assert row["display_metadata"]["fallback_text"] == surface.fallback_text == (
        'Canvas "Release plan": 2 nodes, 1 edge. Labels: B; Ship.')


def test_when_the_app_edited_after_the_agents_base_the_agent_is_told_what_changed_and_the_apps_edit_survives(gw):
    gw.advertise()
    gw.edit()  # the agent last saw revision 1
    gw.apply([{"op": "update", "id": "a", "patch": {"label": "Owner's label", "x": 300}}, {"op": "delete", "id": "b"}], 1)
    gw.emitted.clear()

    refused = gw.edit([{"op": "update", "id": "a", "patch": {"label": "Agent's label"}}], tool_call_id="call_2",
                      base_revision=1)

    assert refused["reason"] == "stale_revision" and refused["revision"] == 2
    assert refused["changed"] == ["a", "b", "e1"] and refused["deleted"] == ["b", "e1"]
    assert refused["changed_elements"] == [node("a", label="Owner's label", x=300)]
    for said in ("revision 2", "a, b, e1", "base_revision 2", "Nothing was applied"):
        assert said in refused["error"]
    assert gw.emitted == [] and gw.store.find_by_name("chat", "plan").revision == 2
    assert document(gw)["elements"] == [node("a", label="Owner's label", x=300)]  # the owner's work stands

    retried = gw.edit([{"op": "update", "id": "a", "patch": {"tone": "ok"}}], tool_call_id="call_3", base_revision=2)
    assert retried["revision"] == 3
    assert document(gw)["elements"] == [node("a", label="Owner's label", x=300, tone="ok")]


def test_a_patch_carries_the_time_and_the_title_and_fallback_text_an_edit_changed(gw):
    gw.edit()
    gw.emitted.clear()

    gw.apply([{"op": "update", "id": "a", "patch": {"label": "Ship"}}], 1)
    gw.apply([{"op": "update", "id": "a", "patch": {"x": 40}}], 2)  # a move: the summary does not change
    gw.edit([{"op": "delete", "id": "b"}], tool_call_id="call_2", base_revision=3, title="Release plan v2")

    relabelled, moved, renamed = gw.events("ui.surface.patch")
    surface = gw.store.find_by_name("chat", "plan")
    assert set(moved) == {"surface_id", "base_revision", "revision", "ops", "updated_at"}
    assert set(relabelled) == set(moved) | {"fallback_text"}
    assert relabelled["fallback_text"] == 'Canvas "Release plan": 2 nodes, 1 edge. Labels: Ship; B.'
    assert set(renamed) == set(moved) | {"fallback_text", "title"}
    assert (renamed["title"], renamed["revision"]) == ("Release plan v2", 4)
    assert renamed["fallback_text"] == surface.fallback_text == 'Canvas "Release plan v2": 1 node. Labels: Ship.'
    assert renamed["updated_at"] == surface.updated_at and renamed["updated_at"].endswith("Z")
    assert gw.events("ui.surface.snapshot") == []  # a rename is a patch too: nothing is resent whole


def test_an_edit_without_a_base_revision_is_told_the_current_one(gw):
    gw.edit()

    refused = gw.edit([{"op": "delete", "id": "a"}], tool_call_id="call_2")

    assert refused["reason"] == "stale_revision" and refused["revision"] == 1 and "base_revision 1" in refused["error"]


@pytest.mark.parametrize("ops, base, code, data", [
    ([{"op": "delete", "id": "a"}], 0, 4090, {"reason": "stale_revision", "revision": 1, "changed": ["a", "b", "e1"]}),
    ([{"op": "delete", "id": "zz"}], 1, 4006, {"reason": "unknown_element", "id": "zz", "index": 0}),
    ([{"op": "select", "ids": []}, {"op": "create", "element": node("a")}], 1, 4093,
     {"reason": "duplicate_element", "id": "a", "index": 1}),
    ([{"op": "create", "element": node("ok")}, {"op": "explode"}], 1, 4007, {"reason": "invalid_op", "index": 1}),
    ([{"op": "create", "element": node(f"n{i}")} for i in range(201)], 1, 4013,
     {"reason": "limit_exceeded", "limit": "operations per batch", "max": 200}),
])
def test_refusals_carry_their_reason_and_extra_data_and_change_nothing(gw, ops, base, code, data):
    gw.edit()
    gw.emitted.clear()

    error = gw.apply(ops, base)["error"]

    assert error["code"] == code
    assert {key: error["data"][key] for key in data} == data
    if data["reason"] == "invalid_op":
        assert error["data"]["message"]
    assert gw.emitted == [] and gw.store.find_by_name("chat", "plan").revision == 1 and len(document(gw)["elements"]) == 3


def test_the_element_limit_is_refused_by_name_over_the_rpc(gw):
    gw.edit([{"op": "create", "element": node(f"n{i}")} for i in range(200)])
    gw.apply([{"op": "create", "element": node(f"m{i}")} for i in range(200)], 1)
    gw.apply([{"op": "create", "element": node(f"k{i}")} for i in range(100)], 2)

    error = gw.apply([{"op": "create", "element": node("one_more")}], 3)["error"]

    assert error["data"] == {"reason": "limit_exceeded", "limit": "elements", "max": 500}
    assert len(document(gw)["elements"]) == 500


def test_another_sessions_canvas_and_a_surface_that_is_not_a_canvas_answer_unknown_surface(gw):
    gw.edit()
    surface_id = gw.store.find_by_name("chat", "plan").surface_id
    gw.emitted.clear()

    for method, params in (("ui.canvas.apply", {"base_revision": 1, "request_id": "r", "ops": [{"op": "delete", "id": "a"}]}),
                           ("ui.canvas.watch", {}), ("ui.canvas.image.put", {"data_base64": base64.b64encode(PNG).decode()}),
                           ("ui.canvas.image.get", {"image_id": "img_" + "0" * 16})):
        for session_id, target in (("ui-2", surface_id), ("ui-1", "s_000000000000")):
            error = gw.call(method, session_id=session_id, surface_id=target, **params)["error"]
            assert (error["code"], error["data"]) == (4004, {"reason": "unknown_surface"}), method
    assert gw.call("ui.surface.get", session_id="ui-2", surface_id=surface_id)["error"]["data"] == {"reason": "unknown_surface"}
    assert gw.emitted == [] and len(document(gw)["elements"]) == 3


@pytest.mark.parametrize("over", [{"base_revision": "1"}, {"base_revision": True}, {"request_id": ""},
                                  {"request_id": "x" * 129}, {"ops": "[]"}, {"surface_id": ""}, {"extra": 1}])
def test_malformed_apply_params_answer_4000(gw, over):
    gw.edit()
    params = {"surface_id": gw.store.find_by_name("chat", "plan").surface_id, "base_revision": 1, "request_id": "r",
              "ops": [], **over}

    assert gw.call("ui.canvas.apply", **params)["error"]["code"] == 4000


def test_an_unknown_session_answers_4001(gw):
    for method in ("ui.canvas.apply", "ui.canvas.watch", "ui.canvas.unwatch", "ui.canvas.image.put", "ui.canvas.image.get"):
        assert gw.call(method, session_id="nope", via=gw.phone, surface_id="s_000000000000", base_revision=1,
                       request_id="r", ops=[], data_base64="AA==", image_id="x")["error"]["code"] in (4000, 4001)


def test_a_repeated_request_id_returns_the_first_result_and_publishes_once(gw):
    gw.edit()
    gw.emitted.clear()
    op = [{"op": "create", "element": node("c")}]

    first = gw.apply(op, 1, request_id="r-1")
    gw.apply([{"op": "delete", "id": "b"}], 2, request_id="r-2")
    again = gw.apply(op, 1, request_id="r-1")

    assert first["result"] == again["result"] == {"revision": 2}
    assert [p["revision"] for p in gw.events("ui.surface.patch")] == [2, 3]
    assert gw.store.find_by_name("chat", "plan").revision == 3


def test_hints_are_published_as_ui_canvas_hint_and_bump_no_revision(gw):
    gw.edit()
    surface_id = gw.store.find_by_name("chat", "plan").surface_id
    gw.emitted.clear()

    app = gw.apply([{"op": "select", "ids": ["a", "b"]}], 0)  # a stale base does not matter: nothing is edited
    agent = gw.edit([{"op": "set_viewport", "x": 10, "y": 20, "zoom": 1.5}, {"op": "select", "ids": ["a"]}],
                    tool_call_id="call_2")

    assert app["result"] == {"revision": 1} and agent["revision"] == 1 and "hints were sent" in agent["message"]
    assert gw.emitted == [
        ("ui.canvas.hint", "ui-1", {"surface_id": surface_id, "select": ["a", "b"]}),
        ("ui.canvas.hint", "ui-1", {"surface_id": surface_id, "select": ["a"], "viewport": {"x": 10, "y": 20, "zoom": 1.5}})]
    gw.events("ui.canvas.hint")
    assert gw.store.revisions("chat", surface_id) == [1] and "viewport" not in json.dumps(document(gw))
    mixed = gw.apply([{"op": "update", "id": "a", "patch": {"x": 1}}, {"op": "select", "ids": ["a"]}], 1)
    assert mixed["result"] == {"revision": 2}
    assert [event for event, _s, _p in gw.emitted[2:]] == ["ui.surface.patch", "ui.canvas.hint"]
    assert gw.emitted[2][2]["ops"] == [{"op": "update", "id": "a", "patch": {"x": 1}}]  # the hint is not an op


def test_a_canvas_survives_the_gateway_restarting(gw, monkeypatch):
    gw.edit([*START, {"op": "create", "element": {"id": "s1", "kind": "stroke", "label": "", "points": [[0, 1.5]]}}])
    surface_id = gw.store.find_by_name("chat", "plan").surface_id
    before = gw.call("ui.surface.get", surface_id=surface_id)["result"]["surface"]

    monkeypatch.setattr(server, "_sessions", {"ui-9": {**gw.sessions["ui-1"], "transport": _Transport()}})
    after = server.dispatch({"id": 1, "method": "ui.surface.get", "params": {"session_id": "ui-9", "surface_id": surface_id}},
                            transport=server._sessions["ui-9"]["transport"])["result"]["surface"]

    assert after == before and after["payload"]["document"]["elements"][-1]["points"] == [[0, 1.5]]


# ── images ──────────────────────────────────────────────────────────────────
def put(gw, data, **over):
    surface_id = gw.store.find_by_name("chat", "plan").surface_id
    return gw.call("ui.canvas.image.put", surface_id=surface_id, data_base64=base64.b64encode(data).decode(), **over)


def test_an_uploaded_image_is_stored_placed_and_read_back_with_its_sniffed_type(gw):
    gw.edit()
    surface_id = gw.store.find_by_name("chat", "plan").surface_id

    stored = put(gw, PNG)["result"]

    assert stored["content_type"] == "image/png" and stored["bytes"] == len(PNG)
    image = {"id": "pic", "kind": "image", "label": "Shot", "x": 0, "y": 0, "w": 40, "h": 30,
             "image_id": stored["image_id"], "alt": "a screenshot"}
    assert gw.apply([{"op": "create", "element": image}], 1)["result"] == {"revision": 2}
    read = gw.call("ui.canvas.image.get", surface_id=surface_id, image_id=stored["image_id"])["result"]
    assert read == {"image_id": stored["image_id"], "content_type": "image/png", "bytes": len(PNG),
                    "data_base64": base64.b64encode(PNG).decode()}
    from hermes_constants import get_hermes_home
    assert (get_hermes_home() / "canvas_images" / "chat" / surface_id / f"{stored['image_id']}.png").read_bytes() == PNG
    missing = gw.call("ui.canvas.image.get", surface_id=surface_id, image_id="img_" + "0" * 16)["error"]
    assert (missing["code"], missing["data"]) == (4004, {"reason": "unknown_image"})
    unplaced = gw.apply([{"op": "update", "id": "pic", "patch": {"image_id": "img_" + "f" * 16}}], 2)["error"]
    assert unplaced["data"]["reason"] == "invalid_op"  # an id this canvas does not store


def test_wrong_types_and_oversize_uploads_are_refused(gw):
    gw.edit()

    for data in (SVG, b"<!doctype html><html></html>", b"GIF89a" + b"\x00" * 20):  # whatever the client calls them
        error = put(gw, data)["error"]
        assert (error["code"], error["data"]["reason"], error["data"]["limit"]) == (4013, "limit_exceeded", "image types")
    big = put(gw, PNG + b"\x00" * 5242880)["error"]
    assert big["data"] == {"reason": "limit_exceeded", "limit": "image bytes", "max": 5242880}
    assert gw.call("ui.canvas.image.put", surface_id=gw.store.find_by_name("chat", "plan").surface_id,
                   data_base64="not base64 !!")["error"]["code"] == 4000
    from hermes_constants import get_hermes_home
    assert not list((get_hermes_home() / "canvas_images").rglob("img_*"))


def test_a_canvas_takes_twenty_images(gw):
    gw.edit()

    ids = [put(gw, PNG + bytes([n]))["result"]["image_id"] for n in range(20)]
    error = put(gw, PNG + b"twenty-one")["error"]

    assert len(set(ids)) == 20
    assert error["data"] == {"reason": "limit_exceeded", "limit": "images per canvas", "max": 20}
    assert put(gw, PNG + bytes([4]))["result"]["image_id"] == ids[4]  # one it has is not another


def test_a_stored_image_cannot_be_read_from_another_session(gw):
    gw.edit()
    surface_id = gw.store.find_by_name("chat", "plan").surface_id
    image_id = put(gw, PNG)["result"]["image_id"]
    gw.edit(session_id="ui-2", tool_call_id="call_o")  # the other conversation has its own canvas called plan
    theirs = gw.store.find_by_name("other", "plan").surface_id

    crossed = gw.call("ui.canvas.image.get", session_id="ui-2", surface_id=surface_id, image_id=image_id)["error"]
    own_canvas = gw.call("ui.canvas.image.get", session_id="ui-2", surface_id=theirs, image_id=image_id)["error"]

    assert (crossed["code"], crossed["data"]) == (4004, {"reason": "unknown_surface"})
    assert own_canvas["data"] == {"reason": "unknown_image"}  # the id alone opens nothing
    placed = gw.call("ui.canvas.apply", session_id="ui-2", surface_id=theirs, base_revision=1, request_id="r", ops=[
        {"op": "create", "element": {"id": "pic", "kind": "image", "label": "", "x": 0, "y": 0, "w": 1, "h": 1,
                                     "image_id": image_id}}])["error"]
    assert placed["data"]["reason"] == "invalid_op"


def test_the_agent_attaches_a_local_image_by_path_inside_the_working_directory_only(gw, tmp_path):
    (gw.work / "shot.png").write_bytes(PNG)
    (gw.work / "page.png").write_bytes(SVG)  # an SVG renamed .png
    outside = tmp_path / "outside.png"
    outside.write_bytes(PNG)
    image = {"id": "pic", "kind": "image", "label": "Shot", "x": 0, "y": 0, "w": 40, "h": 30}
    from hermes_constants import get_hermes_home

    for path, reason in ((str(outside), "invalid_op"), ("../outside.png", "invalid_op"), ("missing.png", "invalid_op"),
                         ("page.png", "limit_exceeded")):
        refused = gw.edit([{"op": "create", "element": image, "image_path": path}])
        assert refused["reason"] == reason, path
    refused = gw.edit([{"op": "create", "element": image, "image_path": "shot.png"}, {"op": "delete", "id": "zz"}])
    assert refused["reason"] == "unknown_element"
    assert gw.store.list_for("chat") == [] and not list((get_hermes_home() / "canvas_images").rglob("img_*"))

    created = gw.edit([{"op": "create", "element": image, "image_path": "shot.png"}])

    stored = document(gw)["elements"][0]
    assert created["revision"] == 1 and "image_path" not in stored and stored["image_id"].startswith("img_")
    read = gw.call("ui.canvas.image.get", surface_id=created["surface_id"], image_id=stored["image_id"])["result"]
    assert base64.b64decode(read["data_base64"]) == PNG and read["content_type"] == "image/png"
    assert gw.edit([{"op": "update", "id": "pic", "patch": {"x": 1}, "image_path": "shot.png"}], tool_call_id="c2",
                   base_revision=1)["reason"] == "invalid_op"


# ── live cards ──────────────────────────────────────────────────────────────
@pytest.fixture
def thread(gw):
    """A running coordinator thread of ``ui-1``, in the real registry."""
    from tools import delegate_tool_registry as registry
    record = {"subagent_id": "sa-0-1a2b3c4d", "goal": "Fix the model picker", "status": "running", "depth": 0,
              "tool_count": 7, "last_tool": "terminal", "pending_question": None, "owner_session_id": "ui-1",
              "owner_transport": gw.phone, "owner_session_record": gw.sessions["ui-1"], "agent": None}
    registry._register_subagent(record)
    yield record
    with registry._active_subagents_lock:
        registry._active_subagents.pop("sa-0-1a2b3c4d", None)


def facts_of(gw, name="plan") -> dict:
    surface_id = gw.store.find_by_name("chat", name).surface_id
    return gw.call("ui.surface.get", surface_id=surface_id)["result"]["surface"]["payload"]["facts"]


def test_a_thread_card_shows_running_waiting_then_done(gw, thread):
    gw.edit([{"op": "create", "element": card("t", "thread", "sa-0-1a2b3c4d")}, {"op": "create", "element": node("n")}])

    running = facts_of(gw)
    thread["pending_question"] = {"question_id": "q_1", "text": "Drop the two AGPL packages?"}
    waiting = facts_of(gw)
    server._on_tool_progress("ui-1", "subagent.complete", None, None, None, subagent_id="sa-0-1a2b3c4d",
                             goal="Fix the model picker", status="completed", summary="All green")
    done = facts_of(gw)

    assert list(running) == ["t"]
    assert running["t"] == {"title": "Fix the model picker", "status": "running", "detail": "Last tool: terminal",
                            "read_at": running["t"]["read_at"], "stale": False}
    assert (waiting["t"]["status"], waiting["t"]["detail"]) == ("waiting", "Drop the two AGPL packages?")
    assert (done["t"]["status"], done["t"]["detail"], done["t"]["stale"]) == ("done", "All green", False)
    server._on_tool_progress("ui-1", "subagent.complete", None, None, None, subagent_id="sa-0-1a2b3c4d",
                             goal="Fix the model picker", status="failed", summary="")
    assert facts_of(gw)["t"]["status"] == "failed"
    assert "facts" not in gw.store.find_by_name("chat", "plan").payload  # never stored


def test_a_finished_thread_is_read_from_the_stored_completion_report_and_a_vanished_one_is_stale(gw, thread):
    gw.edit([{"op": "create", "element": card("t", "thread", "sa-0-1a2b3c4d")},
             {"op": "create", "element": card("u", "thread", "sa-never-existed")},
             {"op": "create", "element": card("o", "thread", "sa-9-other")}])
    seen = facts_of(gw)
    from tools import delegate_tool_registry as registry
    with registry._active_subagents_lock:
        registry._active_subagents.pop("sa-0-1a2b3c4d")  # the gateway restarted: no live record, no memory of the end

    vanished = facts_of(gw)

    assert vanished["t"] == {**seen["t"], "stale": True}  # the last good reading, with its time
    assert vanished["u"] == vanished["o"] == {"stale": True, "status": "unknown"}
    gw.db.append_message("chat", "user", "done", display_kind="async_delegation_complete", display_metadata={
        "threads": [{"subagent_id": "sa-0-1a2b3c4d", "goal": "Fix the model picker", "status": "failed", "tool_count": 12}]})
    gw.db.append_message("other", "user", "done", display_kind="async_delegation_complete", display_metadata={
        "threads": [{"subagent_id": "sa-9-other", "goal": "Another chat's thread", "status": "completed"}]})
    assert facts_of(gw)["t"] == vanished["t"]  # a miss is remembered: the reports are not searched again at once
    server._canvas_book()._failed.clear()  # ... until the failure window (30 s) has passed
    reported = facts_of(gw)
    assert (reported["t"]["status"], reported["t"]["detail"], reported["t"]["stale"]) == ("failed", "failed, 12 tool calls", False)
    assert reported["o"] == {"stale": True, "status": "unknown"}  # a thread of another conversation is not this one's


def test_a_session_card_is_open_running_or_closed(gw):
    gw.db.set_session_title("other", "Budget review")
    gw.edit([{"op": "create", "element": card("s", "session", "other")},
             {"op": "create", "element": card("x", "session", "no-such-session")}])

    opened = facts_of(gw)
    gw.sessions["ui-2"]["running"] = True
    running = facts_of(gw)
    gw.sessions["ui-2"]["running"] = False
    gw.db.end_session("other", "user_exit")
    closed = facts_of(gw)

    assert opened["s"] == {"title": "Budget review", "status": "open", "detail": "0 messages",
                           "read_at": opened["s"]["read_at"], "stale": False}
    assert (running["s"]["status"], closed["s"]["status"]) == ("running", "closed")
    assert opened["x"] == {"stale": True, "status": "unknown"}


def test_an_artifact_card_is_a_file_under_the_working_directory(gw, tmp_path):
    (gw.work / "report.md").write_text("x" * 100)
    outside = tmp_path / "outside.md"
    outside.write_text("no")
    gw.edit([{"op": "create", "element": card("f", "artifact", "report.md")},
             {"op": "create", "element": card("o", "artifact", str(outside))}])

    seen = facts_of(gw)
    (gw.work / "report.md").unlink()
    gone = facts_of(gw)

    assert (seen["f"]["title"], seen["f"]["status"], seen["f"]["stale"]) == ("report.md", "open", False)
    assert seen["f"]["detail"].startswith("100 B, modified ")
    assert seen["o"] == {"stale": True, "status": "unknown"}  # outside the allowed roots: never read
    assert gone["f"] == {**seen["f"], "stale": True}


def test_a_bead_card_runs_bd_in_the_working_directory_and_is_stale_without_it(gw, monkeypatch):
    from ui_surfaces import canvas_facts
    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs["cwd"], kwargs["timeout"]))
        return SimpleNamespace(returncode=0, stdout=json.dumps([{"title": "Ship the canvas", "status": "in_progress",
                                                                 "issue_type": "task", "priority": 1}]))
    gw.edit([{"op": "create", "element": card("b", "bead", "hermes-a1b2")}])
    monkeypatch.setattr(canvas_facts, "_bd_command", lambda: None)
    monkeypatch.setattr(canvas_facts.read_bead, "__kwdefaults__", {
        "run": run, "command": lambda: canvas_facts._bd_command(), "budget": None})

    assert facts_of(gw)["b"] == {"stale": True, "status": "unknown"}  # bd is not installed: stale, no error
    monkeypatch.setattr(canvas_facts, "_bd_command", lambda: "/opt/bin/bd")
    assert facts_of(gw)["b"] == {"stale": True, "status": "unknown"} and calls == []  # not looked for again at once
    server._canvas_book()._failed.clear()  # the failure window (30 s) has passed
    fact = facts_of(gw)["b"]

    assert (fact["title"], fact["status"], fact["detail"], fact["stale"]) == (
        "Ship the canvas", "running", "in_progress, task, P1", False)
    assert calls == [(["/opt/bin/bd", "show", "--id=hermes-a1b2", "--json"], str(gw.work), 3.0)]


# ── watching ────────────────────────────────────────────────────────────────
def test_nothing_polls_until_a_client_watches_and_the_timer_ends_with_the_last_watcher(gw, thread, monkeypatch):
    monkeypatch.setattr(server, "CANVAS_REFRESH_SECONDS", 0.02)
    gw.edit([{"op": "create", "element": card("t", "thread", "sa-0-1a2b3c4d")}])
    surface_id = gw.store.find_by_name("chat", "plan").surface_id
    facts_of(gw)  # reads do not start anything

    assert server._canvas_state["ticker"] is None and server._canvas_refresh() == 0
    assert not [t for t in threading.enumerate() if t.name == "canvas-facts"]

    watched = gw.call("ui.canvas.watch", surface_id=surface_id)["result"]
    ticker = server._canvas_state["ticker"]

    assert watched["revision"] == 1 and watched["facts"]["t"]["status"] == "running"
    assert watched["refresh_seconds"] == 0.02 and ticker is not None and ticker.is_alive()
    gw.emitted.clear()
    thread["pending_question"] = {"question_id": "q_1", "text": "Proceed?"}  # no event announces a question
    wait_until(lambda: gw.events("ui.canvas.facts"), timeout=5)
    (pushed,) = gw.events("ui.canvas.facts")[:1]
    assert pushed["surface_id"] == surface_id and pushed["facts"]["t"]["status"] == "waiting"

    assert gw.call("ui.canvas.unwatch", surface_id=surface_id)["result"] == {"surface_id": surface_id, "watching": False}
    ticker.join(timeout=5)
    assert not ticker.is_alive() and server._canvas_state["ticker"] is None
    gw.emitted.clear()
    thread["pending_question"] = None
    assert not [t for t in threading.enumerate() if t.name == "canvas-facts"]  # nothing left to poll
    assert server._canvas_refresh() == 0 and gw.emitted == []  # no watcher, no reads


def test_a_thread_status_change_pushes_a_facts_event_to_a_watched_canvas_only(gw, thread, monkeypatch):
    monkeypatch.setattr(server, "CANVAS_REFRESH_SECONDS", 3600)  # only the event can cause the push
    gw.edit([{"op": "create", "element": card("t", "thread", "sa-0-1a2b3c4d")},
             {"op": "create", "element": card("f", "artifact", "notes.md")}])
    surface_id = gw.store.find_by_name("chat", "plan").surface_id
    done = {"subagent_id": "sa-0-1a2b3c4d", "goal": "Fix the model picker", "status": "completed", "summary": "All green"}

    server._on_tool_progress("ui-1", "subagent.start", None, None, None, subagent_id="sa-0-1a2b3c4d", goal="Fix")
    assert gw.events("ui.canvas.facts") == []  # nobody has the canvas open

    gw.call("ui.canvas.watch", surface_id=surface_id)
    gw.emitted.clear()
    server._on_tool_progress("ui-1", "subagent.complete", None, None, None, **done)

    assert [event for event, _s, _p in gw.emitted] == ["subagent.complete", "ui.canvas.facts"]
    (pushed,) = gw.events("ui.canvas.facts")
    assert pushed["surface_id"] == surface_id and list(pushed["facts"]) == ["t"]  # partial: only what changed
    assert pushed["facts"]["t"]["status"] == "done" and pushed["facts"]["t"]["stale"] is False
    server._on_tool_progress("ui-1", "subagent.complete", None, None, None, **done)
    assert len(gw.events("ui.canvas.facts")) == 1  # the same state again is not news
    assert gw.store.find_by_name("chat", "plan").revision == 1  # facts never move the revision


def test_a_card_added_to_a_watched_canvas_gets_its_facts_and_a_closed_connection_stops_being_watched(gw, thread, monkeypatch):
    monkeypatch.setattr(server, "CANVAS_REFRESH_SECONDS", 3600)
    gw.edit()
    surface_id = gw.store.find_by_name("chat", "plan").surface_id
    assert gw.call("ui.canvas.watch", surface_id=surface_id)["result"]["facts"] == {}
    gw.emitted.clear()

    gw.apply([{"op": "create", "element": card("t", "thread", "sa-0-1a2b3c4d")}], 1)

    # The edit itself reads no facts: it wakes the timer thread, which sends them at once.
    wait_until(lambda: gw.events("ui.canvas.facts"))
    assert sorted(event for event, _s, _p in gw.emitted) == ["ui.canvas.facts", "ui.surface.patch"]
    assert gw.events("ui.canvas.facts")[0]["facts"]["t"]["status"] == "running"
    assert server._canvas_watched() == [("ui-1", surface_id)]
    gw.sessions["ui-1"]["transport"] = _Transport()  # the watching connection is gone; another one attached
    assert server._canvas_watched() == [] and server._canvas_sent == {}


# ── geometry is not work ────────────────────────────────────────────────────
def test_deleting_or_editing_a_card_of_a_running_thread_leaves_the_thread_untouched(gw, thread, monkeypatch):
    from tools import delegate_tool_registry as registry

    def forbidden(name):
        def call(*_a, **_k):
            raise AssertionError(f"a canvas operation called {name}")
        return call
    for name in ("interrupt_subagent", "steer_subagent", "_unregister_subagent", "_close_subagent_steering",
                 "_handle_control_action", "set_spawn_paused"):
        monkeypatch.setattr(registry, name, forbidden(name))
    for name in ("subagent.interrupt", "subagent.steer", "subagent.reply", "subagent.continue", "prompt.submit",
                 "session.interrupt"):
        if name in server._methods:
            monkeypatch.setitem(server._methods, name, forbidden(name))
    (gw.work / "keep.txt").write_text("keep")
    before = dict(thread)
    gw.edit([{"op": "create", "element": card("t", "thread", "sa-0-1a2b3c4d")},
             {"op": "create", "element": card("s", "session", "other")},
             {"op": "create", "element": card("f", "artifact", "keep.txt")}])
    surface_id = gw.store.find_by_name("chat", "plan").surface_id
    gw.call("ui.canvas.watch", surface_id=surface_id)

    assert gw.apply([{"op": "update", "id": "t", "patch": {"x": 500, "label": "moved"}}], 1)["result"] == {"revision": 2}
    assert gw.apply([{"op": "delete", "id": "t"}, {"op": "delete", "id": "s"}, {"op": "delete", "id": "f"}], 2)["result"] == {"revision": 3}
    assert gw.edit([{"op": "create", "element": card("t", "thread", "sa-0-1a2b3c4d")}, {"op": "delete", "id": "t"}],
                   tool_call_id="call_2", base_revision=3)["revision"] == 4

    with registry._active_subagents_lock:
        assert registry._active_subagents["sa-0-1a2b3c4d"] is thread
    assert dict(thread) == before and thread["status"] == "running"
    assert gw.db.get_session_list_row("other")["ended_at"] is None and (gw.work / "keep.txt").read_text() == "keep"
    assert gw.sessions["ui-1"]["running"] is False and gw.sessions["ui-2"]["running"] is False


# ── diagnostics ─────────────────────────────────────────────────────────────
def test_log_lines_name_ids_and_reasons_and_never_carry_labels_or_content(gw, caplog):
    secret = "the-launch-codes-are-0000"
    with caplog.at_level(logging.INFO, logger="ui_surfaces"):
        gw.edit([{"op": "create", "element": node("a", label=secret, data={"k": secret})}], fallback_text=secret)
        gw.apply([{"op": "update", "id": "a", "patch": {"label": secret + "!"}}], 1)
        gw.apply([{"op": "delete", "id": "zz"}], 2)
        put(gw, PNG)
        put(gw, SVG)
        gw.call("ui.canvas.watch", surface_id=gw.store.find_by_name("chat", "plan").surface_id)

    lines = [record.getMessage() for record in caplog.records]
    events = [line.split()[1] for line in lines]
    assert {"canvas_applied", "canvas_refused", "canvas_image", "canvas_watch"} <= set(events)
    assert not any(secret in line for line in lines)
    assert any("reason=unknown_element" in line for line in lines) and any("reason=created" in line for line in lines)
