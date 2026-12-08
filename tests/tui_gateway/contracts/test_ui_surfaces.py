"""The UI-surface wire (docs/ui-surfaces.md) is declared, and what the gateway produces for it validates:
the widened ``client.capabilities``, the capability keys, the three RPCs and the four events."""

import pytest
from pydantic import ConfigDict

from tests.ui_surfaces.conftest import load
from tui_gateway import server
from tui_gateway.contracts.base import JsonValue
from tui_gateway.contracts.common import SessionLiveInfo
from tui_gateway.contracts.registry import EVENTS, METHODS, ContractViolation, check_payload, check_result, validate_params
from tui_gateway.contracts.ui_surfaces import SurfaceSummary
from ui_surfaces import a2ui, limits
from ui_surfaces.envelope import Surface

SURFACE = Surface(
    surface_id="s_9f2c41a07b3e", conversation_id="chat", name="option_compare", renderer="a2ui",
    renderer_version="1.0", catalog_id=a2ui.HERMES_CATALOG_ID, revision=3, title="Option comparison",
    fallback_text="Three options; B is cheapest.", status="ready", actions=("pick_option",),
    payload={"messages": []}, created_at="2026-11-28T08:00:00Z", updated_at="2026-11-28T08:00:04Z")


def test_client_capabilities_accepts_surfaces_and_still_forbids_unknown_top_level_keys():
    contract = METHODS["client.capabilities"]
    surfaces = {"schema": 1, "renderers": {"a2ui": {"versions": ["1.0"], "catalogs": [a2ui.HERMES_CATALOG_ID]},
                                           "canvas": {"versions": ["1"]}}, "max_payload_bytes": 262144}

    assert validate_params(contract, {"server_requests": True, "surfaces": surfaces})[1] is None
    assert validate_params(contract, {"surfaces": None})[1] is None
    assert validate_params(contract, {"surfaces": {**surfaces, "newer_key": 1}})[1] is None  # ignored inside
    assert "surface" in validate_params(contract, {"surface": surfaces})[1]
    parsed = contract.params.model_validate({"surfaces": surfaces})
    assert parsed.surfaces.schema_version == 1 and parsed.surfaces.renderers["a2ui"].versions == ["1.0"]
    check_result(contract, {"server_requests": ["clarify"], "declines_not_shown": True,
                            "canonical_clarify_batch": True,
                            "surfaces": {"schema": limits.SCHEMA, "max_payload_bytes": limits.MAX_PAYLOAD_BYTES}})


def test_session_info_carries_the_surface_keys_and_validates():
    info = server._session_info(None, {"session_key": ""})

    assert {"ui.surfaces", "ui.a2ui"} <= set(info["capabilities"])
    assert SessionLiveInfo.model_validate(info).capabilities == info["capabilities"]
    assert tuple(server.SURFACE_CAPABILITIES) == (
        "ui.surfaces", "ui.a2ui", "ui.ask", "ui.canvas", "ui.canvas.create", "ui.canvas.actions",
        "ui.canvas.selection", "ui.canvas.patch_meta", "ui.mock", "ui.mock.comment_frame", "ui.vega_lite",
        "ui.mcp_apps")
    # A capability is advertised only with what it names registered on this gateway.
    assert all(name in METHODS and name in server._methods
               for name in ("ui.surface.get", "ui.surface.list", "ui.surface.action"))
    from toolsets import TOOLSETS
    # design_artifact_export rides the same negotiation, gated again by design_artifacts.enabled.
    assert TOOLSETS["ui_surfaces"]["tools"] == ["ui_render", "ui_ask", "design_artifact_export"]


def test_the_envelope_a_store_produces_matches_its_contract():
    whole, summary = SURFACE.envelope(), SURFACE.envelope(with_payload=False)

    check_result(METHODS["ui.surface.get"], {"surface": whole})
    check_result(METHODS["ui.surface.list"], {"surfaces": [summary], "open_asks": []})
    assert list(whole) == ["schema", "surface_id", "name", "renderer", "renderer_version", "catalog_id", "revision",
                           "title", "fallback_text", "status", "actions", "payload", "created_at", "updated_at"]
    assert "message_id" not in whole  # absent, not null, until the transcript row exists
    with pytest.raises(ContractViolation):
        check_result(METHODS["ui.surface.get"], {"surface": summary})  # a get always carries the payload
    with pytest.raises(ContractViolation):
        check_result(METHODS["ui.surface.get"], {"surface": {**whole, "status": "sleeping"}})
    with pytest.raises(ContractViolation):
        check_result(METHODS["ui.surface.get"], {"surface": {**whole, "session_id": "ui-1"}})


class _OlderClientEnvelope(SurfaceSummary):
    """The envelope as a client written before ``size_hint`` reads it: the old fields, unknown keys ignored."""

    model_config = ConfigDict(extra="ignore", populate_by_name=True)
    payload: JsonValue


def test_size_hint_is_optional_on_the_wire_and_an_older_client_ignores_it():
    hinted = load("render/valid_metric_card.json")["envelope"]
    bare = {key: value for key, value in hinted.items() if key != "size_hint"}

    assert hinted["size_hint"]["blocks"]
    for envelope in (hinted, bare):  # optional both ways: an older gateway sends none
        check_result(METHODS["ui.surface.get"], {"surface": envelope})
        check_payload("ui.surface.snapshot", {"surface": envelope})
    # An older client reads the same surface from either, and nothing else in the envelope moved.
    assert _OlderClientEnvelope.model_validate(hinted).model_dump() == _OlderClientEnvelope.model_validate(bare).model_dump()
    assert list(bare) == list(SURFACE.envelope())
    assert list(hinted).index("size_hint") == list(hinted).index("payload") + 1
    # What the gateway sends is checked: a list row never carries a hint, and a hint has the declared shape.
    with pytest.raises(ContractViolation):
        check_result(METHODS["ui.surface.list"], {
            "surfaces": [{key: value for key, value in hinted.items() if key != "payload"}], "open_asks": []})
    for bad in ({"v": 1, "blocks": [{"kind": "sparkle"}]}, {"blocks": []}, {"v": 1, "blocks": [{"kind": "text", "px": 40}]}):
        with pytest.raises(ContractViolation):
            check_result(METHODS["ui.surface.get"], {"surface": {**hinted, "size_hint": bad}})


def test_action_params_and_results_are_declared():
    contract = METHODS["ui.surface.action"]
    params = {"session_id": "ui-1", "surface_id": "s_9f2c41a07b3e", "revision": 3, "action": "pick_option",
              "request_id": "0b9c2f6e", "context": {"option": "B"}}

    assert validate_params(contract, params)[1] is None
    assert "context.option" not in str(validate_params(contract, params)[1])  # context is the client's own object
    assert validate_params(contract, {**params, "confirm": True})[1] is not None
    check_result(contract, {"kind": "follow_up", "revision": 3})
    check_result(contract, {"kind": "answer", "revision": 4})
    with pytest.raises(ContractViolation):
        check_result(contract, {"kind": "tool_call", "revision": 3})


def test_the_four_events_match_their_contracts():
    sid = SURFACE.surface_id
    check_payload("ui.surface.snapshot", {"surface": SURFACE.envelope()})
    check_payload("ui.surface.patch", {"surface_id": sid, "base_revision": 3, "revision": 4, "messages": [
        {"version": "1.0", "updateDataModel": {"surfaceId": sid, "path": "/x", "value": 1}}]})
    check_payload("ui.surface.patch", {"surface_id": sid, "base_revision": 3, "revision": 4, "messages": [],
                                       "status": "ready", "actions": ["pick_option"]})
    check_payload("ui.surface.status", {"surface_id": sid, "revision": 4, "status": "waiting"})
    check_payload("ui.surface.status", {"surface_id": sid, "revision": 4, "status": "error", "reason": "timeout"})
    check_payload("ui.surface.removed", {"surface_id": sid, "revision": 5})
    assert {"ui.surface.snapshot", "ui.surface.patch", "ui.surface.status", "ui.surface.removed"} <= set(EVENTS)
    for event, bad in (("ui.surface.status", {"surface_id": sid, "revision": 4, "status": "maybe"}),
                       ("ui.surface.removed", {"surface_id": sid}),
                       ("ui.surface.patch", {"surface_id": sid, "revision": 4, "messages": []}),
                       ("ui.surface.snapshot", {"surface": SURFACE.envelope(with_payload=False)})):
        with pytest.raises(ContractViolation):
            check_payload(event, bad)
