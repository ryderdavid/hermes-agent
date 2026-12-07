"""The structural ``size_hint`` (docs/ui-surfaces.md §2): derived from the complete message list, over the
shared fixtures, and absent whenever the surface cannot be measured exactly."""

import glob
from pathlib import Path

import pytest

from tests.ui_surfaces.conftest import FIXTURES, load
from ui_surfaces import a2ui, limits
from ui_surfaces.envelope import Surface
from ui_surfaces.size_hint import KINDS, size_hint

VALID = sorted(Path(p).relative_to(FIXTURES).as_posix() for p in glob.glob(str(FIXTURES / "render" / "valid_*.json")))


def _payload(source: str, data: dict | None = None) -> dict:
    return a2ui.compile_surface(source, surface_id="s_0123456789ab", data=data).payload


def _surface(payload: dict, renderer: str = "a2ui") -> Surface:
    return Surface(surface_id="s_0123456789ab", conversation_id="chat", name="card", renderer=renderer,
                   renderer_version="1.0", catalog_id=a2ui.HERMES_CATALOG_ID, revision=1, title="Card",
                   fallback_text="A card.", status="ready", actions=(), payload=payload,
                   created_at="2026-12-07T08:00:00Z", updated_at="2026-12-07T08:00:00Z")


def _blocks(payload: dict) -> list[dict] | None:
    hint = size_hint(payload)
    return None if hint is None else hint["blocks"]


@pytest.mark.parametrize("path", VALID)
def test_every_valid_fixture_carries_the_hint_its_payload_gives(path):
    envelope = load(path)["envelope"]

    assert envelope["size_hint"] == size_hint(envelope["payload"])
    assert envelope["size_hint"]["v"] == 1 and envelope["size_hint"]["blocks"]
    for block in envelope["size_hint"]["blocks"]:
        assert block["kind"] in KINDS
        assert set(block) - {"kind"} <= {"lines", "count", "aspect"}


@pytest.mark.parametrize(("path", "blocks"), [
    ("render/valid_metric_card.json", [{"kind": "text", "lines": 3}, {"kind": "rows", "count": 3}]),
    ("render/valid_table_bound.json", [{"kind": "table", "count": 2}]),  # rows read from the data model
    ("render/valid_chart_follows_slider.json", [{"kind": "control", "count": 1}, {"kind": "chart", "aspect": 1.6}]),
    ("render/valid_chart_pie.json", [{"kind": "chart", "aspect": 2.0}]),
    ("render/valid_bar_list.json", [{"kind": "rows", "count": 3}]),
    # Three Metrics side by side are one band; the picker and the button row are two controls.
    ("render/valid_follow_up_card.json", [{"kind": "text", "lines": 3}, {"kind": "control", "count": 2}]),
    # A flow to the right of four layers, one node deep: wide and short.
    ("render/valid_diagram.json", [{"kind": "diagram", "aspect": 12.5}]),
])
def test_known_fixtures_give_the_expected_blocks(path, blocks):
    assert _blocks(load(path)["envelope"]["payload"]) == blocks


def test_a_header_five_rows_and_a_chart_give_one_block_each_whatever_the_row_values():
    rows = ", ".join(f'StatusRow("Region {i}", "ok", $/d{i})' for i in range(5))
    source = (f'root = Card(Column([Text("Rollout"), {rows}, '
              'Chart("line", [{name: "Errors", points: [{x: 1, y: 2}, {x: 2, y: 3}]}], "Errors fell.", '
              'provenance="measured", unit="count", as_of="2026-12-07T14:02:00Z")]))')
    empty = _payload(source)
    filled = _payload(source, data={f"d{i}": "x" * 120 for i in range(5)})

    assert _blocks(empty) == [{"kind": "text", "lines": 1}, {"kind": "rows", "count": 5},
                              {"kind": "chart", "aspect": 1.6}]
    assert size_hint(filled) == size_hint(empty)  # values still streaming reserve the same height


def test_a_surface_with_no_measurable_block_gets_no_hint():
    payload = _payload('root = Column([Divider(), Icon("info")])')

    assert size_hint(payload) is None
    assert "size_hint" not in _surface(payload).envelope()


def test_no_hint_when_the_surface_cannot_be_measured_exactly():
    base = _payload('root = Table([{key: "a", label: "A"}], $/rows)', data={"rows": [{"a": 1}]})
    unbound = _payload('root = Table([{key: "a", label: "A"}], $/rows)')
    unknown = {"messages": [{"version": "1.0", "createSurface": {"surfaceId": "s", "components": [
        {"id": "root", "component": "Heatmap"}]}}]}
    cycle = {"messages": [{"version": "1.0", "createSurface": {"surfaceId": "s", "components": [
        {"id": "root", "component": "Column", "children": ["a"]},
        {"id": "a", "component": "Card", "child": "root"}]}}]}
    no_root = {"messages": [{"version": "1.0", "createSurface": {"surfaceId": "s", "components": [
        {"id": "top", "component": "Text", "text": "Hi"}]}}]}

    assert _blocks(base) == [{"kind": "table", "count": 1}]
    for payload in (unbound, unknown, cycle, no_root, {}, {"messages": "x"}):
        assert size_hint(payload) is None


def test_the_data_model_after_every_update_is_what_counts():
    template = {"messages": [
        {"version": "1.0", "createSurface": {"surfaceId": "s", "components": [
            {"id": "root", "component": "List", "children": {"componentId": "row", "path": "/items"}},
            {"id": "row", "component": "StatusRow", "label": {"@path": "name"}, "status": "ok"}],
            "dataModel": {"items": [{"name": "a"}]}}},
        {"version": "1.0", "updateDataModel": {"surfaceId": "s", "path": "/items",
                                               "value": [{"name": "a"}, {"name": "b"}, {"name": "c"}]}}]}

    assert _blocks(template) == [{"kind": "rows", "count": 3}]
    assert _blocks(load("render/valid_json_messages.json")["envelope"]["payload"]) == [{"kind": "text", "lines": 2}]


def test_tabs_modal_and_text_lines():
    payload = {"messages": [{"version": "1.0", "createSurface": {"surfaceId": "s", "components": [
        {"id": "root", "component": "Column", "children": ["tabs", "dialog", "note"]},
        {"id": "tabs", "component": "Tabs", "tabs": [{"title": "One", "child": "chart"}, {"title": "Two", "child": "t"}]},
        {"id": "chart", "component": "Chart", "kind": "bar", "series": [], "summary": "s"},
        {"id": "t", "component": "Text", "text": "never shown first"},
        {"id": "dialog", "component": "Modal", "trigger": "open", "content": "t"},
        {"id": "open", "component": "Button", "child": "label"},
        {"id": "label", "component": "Text", "text": "Open"},
        {"id": "note", "component": "Text", "text": "one\ntwo\nthree"}]}}]}

    assert _blocks(payload) == [{"kind": "control", "count": 1}, {"kind": "chart", "aspect": 1.6},
                                {"kind": "control", "count": 1}, {"kind": "text", "lines": 3}]


def test_a_surface_needing_more_blocks_than_the_limit_gets_none():
    count = limits.MAX_SIZE_HINT_BLOCKS + 1
    components = [{"id": "root", "component": "Column", "children": [f"c{i}" for i in range(count)]}]
    components += [{"id": f"c{i}", "component": "Chart", "kind": "line", "series": [], "summary": "s"}
                   for i in range(count)]
    payload = {"messages": [{"version": "1.0", "createSurface": {"surfaceId": "s", "components": components}}]}

    assert size_hint(payload) is None
    components[0]["children"].pop()
    assert len(_blocks(payload)) == limits.MAX_SIZE_HINT_BLOCKS


def test_only_a2ui_envelopes_with_a_payload_carry_it():
    payload = load("render/valid_metric_card.json")["envelope"]["payload"]

    assert "size_hint" in _surface(payload).envelope()
    assert "size_hint" not in _surface(payload).envelope(with_payload=False)
    assert "size_hint" not in _surface({"document": {"elements": []}}, renderer="canvas").envelope()


def test_a_sequence_is_a_table_of_its_messages_and_frames_add_the_stepper():
    """Catalog 1.1 (hermes-agent-dc5.7): a Sequence's height is its rows, whatever its width; a walkthrough
    adds one control row under a Diagram or a Sequence."""
    assert _blocks(load("render/valid_sequence_v1_1.json")["envelope"]["payload"]) == [
        {"kind": "table", "count": 6}, {"kind": "control", "count": 1}]
    framed = _blocks(load("render/valid_diagram_frames_v1_1.json")["envelope"]["payload"])
    assert framed[0]["kind"] == "diagram" and framed[1:] == [{"kind": "control", "count": 1}]
