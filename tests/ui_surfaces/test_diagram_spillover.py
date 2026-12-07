"""A Diagram over 40 nodes (openspec hermes-catalog-v1-1, C3-D8, task 7.1): catalog 1.1 takes up to 200 nodes,
400 edges and 200 members per group, which a client shows as a poster that opens the canvas over 40. A viewer on
catalog 1 still takes 40: the write is refused with a plain sentence, and no streamed part carries more."""

import json
import socket

import pytest

from tests.ui_surfaces.conftest import load
from ui_surfaces import a2ui
from ui_surfaces.streaming import SurfaceStream

SID = "s_0123456789ab"


@pytest.fixture(autouse=True)
def _no_sockets(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("a spillover test opened a socket")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


def diagram(nodes: int, *, edges: int | None = None, members: int = 0, highlight: int = 0) -> dict:
    ids = [f"n{index}" for index in range(nodes)]
    component = {"id": "root", "component": "Diagram", "nodes": [{"id": i, "label": i.upper()} for i in ids],
                 "edges": [{"from": ids[index % nodes], "to": ids[(index + 1) % nodes]}
                           for index in range(nodes - 1 if edges is None else edges)],
                 "summary": f"{nodes} nodes in a chain."}
    if members:
        component["groups"] = [{"id": "g", "label": "Group", "members": ids[:members]}]
    if highlight:
        component["frames"] = [{"highlight": ids[:highlight], "note": "All of these."}]
    return component


def source(*components: dict) -> str:
    return json.dumps([{"version": "1.0", "createSurface": {"surfaceId": "x", "components": list(components)}}])


def compile_as(component: dict, catalog: str = a2ui.HERMES_CATALOG_ID) -> a2ui.Compiled:
    return a2ui.compile_surface(source(component), surface_id=SID, catalog_id=catalog)


def refusal(component: dict, catalog: str = a2ui.HERMES_CATALOG_ID) -> a2ui.A2uiError:
    with pytest.raises(a2ui.A2uiError) as caught:
        compile_as(component, catalog)
    return caught.value


def _schema(path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))["components"]["Diagram"]["properties"]


def test_catalog_1_1_takes_200_nodes_400_edges_and_200_members_and_catalog_1_is_unchanged():
    current, frozen = _schema(a2ui.HERMES_CATALOG_PATH), _schema(a2ui.HERMES_V1_CATALOG_PATH)
    assert (current["nodes"]["maxItems"], current["edges"]["maxItems"]) == (200, 400)
    assert current["groups"]["maxItems"] == frozen["groups"]["maxItems"] == 10
    assert current["groups"]["items"]["properties"]["members"]["maxItems"] == 200
    # A frame may highlight any of the nodes, as a Sequence frame may highlight any actor or message.
    assert current["frames"]["items"]["properties"]["highlight"]["maxItems"] == 200
    assert (frozen["nodes"]["maxItems"], frozen["edges"]["maxItems"]) == (40, 80)
    assert frozen["groups"]["items"]["properties"]["members"]["maxItems"] == 40
    description = json.loads(a2ui.HERMES_CATALOG_PATH.read_text(encoding="utf-8"))["components"]["Diagram"]["description"]
    assert "Up to 200 nodes, 400 edges and 10 groups" in description and "opens the diagram in the canvas" in description


@pytest.mark.parametrize("nodes", [40, 41, 120, 200])
def test_catalog_1_1_accepts_a_diagram_up_to_200_nodes(nodes):
    compile_as(diagram(nodes, edges=min(400, 2 * nodes), members=nodes, highlight=nodes))


@pytest.mark.parametrize("component, sentence", [
    (diagram(201), "This Diagram has 201 nodes; a Diagram takes at most 200 nodes."),
    (diagram(60, edges=401), "This Diagram has 401 edges; a Diagram takes at most 400 edges."),
], ids=["201_nodes", "401_edges"])
def test_catalog_1_1_refuses_past_its_caps_with_a_plain_sentence(component, sentence):
    error = refusal(component)
    assert error.code == "invalid_payload" and error.messages[0].startswith(sentence)
    assert "say in text what was left out" in error.messages[0] and len(error.messages[0]) <= 400


@pytest.mark.parametrize("component, sentence", [
    (diagram(41), "This Diagram has 41 nodes; the app showing this chat draws Hermes catalog 1 only, where a Diagram "
                  "takes at most 40 nodes."),
    (diagram(30, edges=81), "This Diagram has 81 edges;"),
    (diagram(40, members=40, edges=10), None),
], ids=["41_nodes", "81_edges", "at_the_v1_caps"])
def test_a_viewer_on_catalog_1_still_takes_40_nodes(component, sentence):
    if sentence is None:
        compile_as(component, a2ui.HERMES_V1_CATALOG_ID)
        return
    error = refusal(component, a2ui.HERMES_V1_CATALOG_ID)
    assert error.code == "invalid_payload" and error.messages[0].startswith(sentence)
    compile_as(component)  # catalog 1.1 draws it


def test_the_fixtures_at_41_and_200_nodes():
    for name, count in (("valid_diagram_41_nodes_v1_1", 41), ("valid_diagram_200_nodes_v1_1", 200)):
        fixture = load(f"render/{name}.json")
        assert fixture["envelope"]["catalog_id"] == a2ui.HERMES_CATALOG_ID
        (flow,) = fixture["envelope"]["payload"]["messages"][0]["createSurface"]["components"]
        assert len(flow["nodes"]) == count
        assert a2ui.compile_surface(fixture["tool_args"]["a2ui"], surface_id=fixture["surface_id"]).payload == \
            fixture["envelope"]["payload"]
    for name, catalog in (("invalid_diagram_201_nodes", a2ui.HERMES_CATALOG_ID),
                          ("invalid_diagram_41_nodes_for_v1_viewer", a2ui.HERMES_V1_CATALOG_ID)):
        fixture = load(f"render/{name}.json")
        assert fixture["catalog_id"] == catalog and fixture["expect"]["reason"] == "invalid_payload"
        with pytest.raises(a2ui.A2uiError) as caught:
            a2ui.compile_surface(fixture["tool_args"]["a2ui"], surface_id=SID, catalog_id=catalog)
        assert " ".join(caught.value.messages) == fixture["expect"]["tool_result"]["error"]


# ── streamed parts follow the snapshot's rule ─────────────────────────────────────────────

# The Diagram is not the last statement or message: the last one is only complete in the snapshot.
_NODES = ", ".join(f'{{id: "n{index}", label: "N{index}"}}' for index in range(41))
BIG_EXPRESS = (
    'root = Card(Column([intro, flow, outro]))\n'
    'intro = Text("Every build stage, in order.")\n'
    f'flow = Diagram([{_NODES}], [{{from: "n0", to: "n1"}}], "41 build stages.")\n'
    'outro = Text("Stage 40 ships once every earlier stage has passed, and nothing ships before it.")')
BIG_JSON = json.dumps([
    {"version": "1.0", "createSurface": {"components": [
        {"id": "root", "component": "Card", "child": "col"},
        {"id": "col", "component": "Column", "children": ["intro", "flow", "outro"]},
        {"id": "intro", "component": "Text", "text": "Every build stage, in order."}]}},
    {"version": "1.0", "updateComponents": {"components": [{**diagram(41), "id": "flow"}]}},
    {"version": "1.0", "updateComponents": {"components": [
        {"id": "outro", "component": "Text",
         "text": "Stage 40 ships once every earlier stage has passed, and nothing ships before it."}]}}])


def _streamed(raw_source: str, size: int, catalog: str) -> tuple[SurfaceStream, list[dict]]:
    raw = json.dumps({"name": "stages", "title": "Stages", "fallback_text": "41 build stages.", "a2ui": raw_source})
    stream = SurfaceStream("ui_render", "call_1", lambda _name: (SID, 2, catalog), clock=iter(range(10**6)).__next__)
    parts = [part for i in range(0, len(raw), size) for part in stream.feed(raw[i:i + size])]
    return stream, [c for part in parts for m in part["messages"]
                    for c in (m.get("createSurface") or m.get("updateComponents") or {}).get("components", ())]


@pytest.mark.parametrize("raw_source", [BIG_EXPRESS, BIG_JSON], ids=["express", "direct_json"])
@pytest.mark.parametrize("size", [9, 64])
def test_a_v1_viewer_is_never_streamed_a_diagram_over_40_nodes(raw_source, size):
    stream, streamed = _streamed(raw_source, size, a2ui.HERMES_V1_CATALOG_ID)
    assert "intro" in {c["id"] for c in streamed}  # parts before the Diagram went out
    assert all(len(c.get("nodes", ())) <= 40 for c in streamed if c["component"] == "Diagram")
    assert stream._dead  # the compile refuses the call; the parts already sent are withdrawn with it
    with pytest.raises(a2ui.A2uiError):
        a2ui.compile_surface(raw_source, surface_id=SID, catalog_id=a2ui.HERMES_V1_CATALOG_ID)
    # A catalog 1.1 viewer is streamed the whole diagram, and the compile accepts it.
    _stream, streamed = _streamed(raw_source, size, a2ui.HERMES_CATALOG_ID)
    assert any(len(c.get("nodes", ())) == 41 for c in streamed if c["component"] == "Diagram")
    a2ui.compile_surface(raw_source, surface_id=SID)
