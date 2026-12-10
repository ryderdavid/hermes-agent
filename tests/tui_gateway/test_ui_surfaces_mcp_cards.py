"""Rung 1 cards from MCP results through the gateway (openspec mcp-apps-host tasks 1.1 and 1.2;
docs/ui-surfaces.md §14): the session's viewers, the local-model guardrail, the snapshot and the row anchor.

Real dispatch, store and validator; the MCP result is a fake in the hosted Fastmail server's documented shape.
"""

import json
from types import SimpleNamespace

from tests.tui_gateway.test_ui_surfaces import gw  # the fixture
from tests.ui_surfaces.conftest import load
from tui_gateway import server
from ui_surfaces import a2ui, mcp_results, runtime

V1_1 = {"schema": 1, "renderers": {"a2ui": {"versions": ["1.0"], "catalogs": [a2ui.HERMES_CATALOG_ID]}}}
TOOL = "mcp__fastmail__search_email"


def _offer(gw, case_name="fastmail_search_email", *, session_id="ui-1", tool_call_id="call_mcp_1"):
    """One MCP tool result offered inside a turn of *session_id*, as the MCP handler does after the call."""
    from tools.approval_context import reset_current_observability_context, set_current_observability_context
    case = load(f"mcp/{case_name}.json")
    text = "\n".join(block["text"] for block in case["result"]["content"])
    tokens = server._set_session_context(gw.sessions[session_id]["session_key"], ui_session_id=session_id)
    ids = set_current_observability_context(tool_call_id=tool_call_id)
    try:
        return mcp_results.offer(case["server"], case["tool"], case["result"]["structuredContent"], text)
    finally:
        reset_current_observability_context(ids)
        server._clear_session_context(tokens)


def _cards(gw, key="chat"):
    from ui_surfaces.store import conversation_id
    return gw.store.list_for(conversation_id(gw.db, key))


def test_the_gateway_installs_its_half():
    assert runtime.mcp_card_publisher() == server._surface_mcp_card


def test_a_recognised_result_is_drawn_and_its_mcp_row_annotated(gw):
    gw.advertise(surfaces=V1_1)

    note = _offer(gw)

    (surface,) = _cards(gw)
    assert note == mcp_results.note_for_model(surface)
    (_event, sid, payload), = [e for e in gw.emitted if e[0] == "ui.surface.snapshot"]
    envelope = payload["surface"]
    assert (sid, envelope["surface_id"], envelope["catalog_id"]) == ("ui-1", surface.surface_id, a2ui.HERMES_CATALOG_ID)
    assert envelope["payload"]["source"] == {"kind": "mcp", "server": "fastmail", "label": "Fastmail",
                                             "tool": "search_email", "via": "mapper"}
    assert "message_id" not in envelope  # the tool row does not exist yet

    gw.db.append_message("chat", "assistant", "", tool_calls=[
        {"id": "call_mcp_1", "type": "function", "function": {"name": TOOL, "arguments": "{}"}}])
    row = gw.db.append_message("chat", "tool", json.dumps({"result": "…", "ui_card": note}), tool_name=TOOL,
                               tool_call_id="call_mcp_1")
    server._on_tool_progress("ui-1", "tool.completed", TOOL, None, None, result="{}")

    (stored,) = _cards(gw)
    assert stored.message_id == row
    got = server.dispatch({"id": 1, "method": "ui.surface.get", "params": {"session_id": "ui-1",
                                                                           "surface_id": surface.surface_id}},
                          transport=gw.phone)["result"]["surface"]
    assert got["message_id"] == str(row) and got["payload"]["source"]["server"] == "fastmail"


def test_only_the_named_mcp_tool_row_is_annotated(gw):
    gw.advertise(surfaces=V1_1)
    _offer(gw)
    gw.db.append_message("chat", "tool", "{}", tool_name="mcp__fastmail__read_email", tool_call_id="call_mcp_1")
    server._on_tool_progress("ui-1", "tool.completed", "mcp__fastmail__read_email", None, None, result="{}")
    assert _cards(gw)[0].message_id is None


def test_an_unrecognised_result_draws_nothing(gw):
    gw.advertise(surfaces=V1_1)
    assert _offer(gw, "fastmail_unrecognised") is None
    assert _cards(gw) == [] and gw.emitted == []


def test_no_capable_viewer_draws_nothing(gw):
    assert _offer(gw) is None  # ui-1's client never advertised surfaces
    assert _cards(gw) == [] and gw.emitted == []


def test_a_local_model_turn_draws_nothing(gw):
    gw.advertise(surfaces=V1_1)
    gw.sessions["ui-1"]["agent"] = SimpleNamespace(provider="lmstudio", base_url="http://127.0.0.1:1234/v1",
                                                   requested_provider="lmstudio")
    assert _offer(gw) is None
    assert _cards(gw) == [] and gw.emitted == []


def test_a_server_card_with_an_unknown_component_draws_nothing(gw):
    gw.advertise(surfaces=V1_1)
    assert _offer(gw, "server_a2ui_unknown_component") is None
    assert _offer(gw, "server_a2ui") is not None
    (surface,) = _cards(gw)
    assert surface.title == "Ticket queue" and surface.payload["source"]["via"] == "server"


def test_ui_render_cannot_take_over_a_card(gw):
    gw.advertise(surfaces=V1_1)
    _offer(gw)
    name = _cards(gw)[0].name
    result = gw.render({"name": name, "title": "x", "fallback_text": "x", "a2ui": 'root = Text("x")'},
                       tool_call_id="call_r")
    assert result["reason"] == "invalid_name"
