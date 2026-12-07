"""Streamed surface parts (openspec surface-streaming, SS1-SS3, SS5, SS7): the incremental reader of a call's
argument JSON and the SDK-fed stream of whole, checked A2UI messages. No model and no socket: fragments are
cut from fixed argument objects."""

import json
import socket
from itertools import pairwise

import pytest

from ui_surfaces import a2ui
from ui_surfaces.streaming import BATCH_SECONDS, ArgumentReader, SurfaceStream

SURFACE_ID = "s_0123456789ab"
TARGET = (SURFACE_ID, 3, a2ui.HERMES_CATALOG_ID)
EXPRESS = (
    'root = Card(Column([title, rows]))\n'
    'title = Text("Plans compared")\n'
    'rows = Column([r1, r2, r3])\n'
    'r1 = Text("Managed: $1,900 a month, no ops work")\n'
    'r2 = Text("Self-hosted: $1,240 a month")\n'
    'r3 = Text("Hybrid: $1,500 a month")')
DIRECT_JSON = json.dumps([
    {"version": "1.0", "createSurface": {"surfaceId": "main", "catalogId": a2ui.BASIC_CATALOG_ID, "components": [
        {"id": "root", "component": "Card", "child": "col"},
        {"id": "col", "component": "Column", "children": ["a", "b"]},
        {"id": "a", "component": "Text", "text": "Alpha line"},
        {"id": "b", "component": "Text", "text": "Beta line"}]}},
    {"version": "1.0", "updateComponents": {"components": [
        {"id": "b", "component": "Text", "text": "Beta, revised"},
        {"id": "c", "component": "Text", "text": "Gamma"}]}}])


@pytest.fixture(autouse=True)
def _no_sockets(monkeypatch):
    """Nothing here talks to a network: any connect, local or not, fails the test."""
    def refuse(*_args, **_kwargs):
        raise AssertionError("a streaming test opened a socket")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


def _args(source: str, **over) -> dict:
    return {"name": "plans", "title": "Plans", "fallback_text": "Three plans; self-hosted is cheapest.",
            "a2ui": source, **over}


def _fragments(text: str, size: int) -> list[str]:
    return [text[i:i + size] for i in range(0, len(text), size)]


class _Clock:
    def __init__(self, step: float) -> None:
        self.now, self.step = 0.0, step

    def __call__(self) -> float:
        self.now += self.step
        return self.now


def _run(raw: str, size: int = 7, *, step: float = 1.0, resolve=lambda _name: TARGET):
    stream = SurfaceStream("ui_render", "call_1", resolve, clock=_Clock(step))
    parts = [part for fragment in _fragments(raw, size) for part in stream.feed(fragment)]
    return stream, parts


# ── the argument reader ──────────────────────────────────────────────────────

@pytest.mark.parametrize("size", [1, 2, 3, 5, 64, 10_000])
@pytest.mark.parametrize("ascii_only", [True, False])
def test_the_reader_hands_on_the_source_decoded_and_records_the_other_values(size, ascii_only):
    args = _args('root = Text("a \\"quoted\\" word, é and 😀")\n',
                 title="Café ☕ 😀", fallback_text='Say "hi" \\ back', data={"rows": [1, {"x": "}"}], "none": None},
                 timeout_seconds=30, strict=True)
    raw = json.dumps(args, ensure_ascii=ascii_only)
    reader, source = ArgumentReader(), ""

    for fragment in _fragments(raw, size):
        source += reader.feed(fragment)

    assert not reader.failed and reader.complete
    assert source == args["a2ui"]
    assert {key: reader.values[key] for key in args if key != "a2ui"} == {
        key: value for key, value in args.items() if key != "a2ui"}
    assert "a2ui" not in reader.values  # the source is handed on, never kept twice


def test_the_reader_gives_up_on_text_that_is_not_an_argument_object():
    for raw in ('["a2ui"]', '{"a2ui" "x"}', '{"a2ui": "x" "y"}', '{"n": 1]'):
        reader = ArgumentReader()
        reader.feed(raw)
        assert reader.failed and not reader.complete, raw


def test_the_reader_is_complete_only_when_the_object_closes():
    reader = ArgumentReader()
    reader.feed('{"name": "plans", "a2ui": "root = Text(\\"x\\")"')
    assert not reader.complete and reader.values["name"] == "plans"
    reader.feed("}")
    assert reader.complete


# ── the stream: whole, checked messages in SDK order ────────────────────────

def _reference(raw: str, size: int) -> list[dict]:
    """What the SDK emits for the same source cut at the same places, up to the fragment that completes the
    call (that one is never sent: the snapshot follows)."""
    from a2ui.inference_formats.express import ExpressParser
    from a2ui.parser.messages import to_message_dicts
    reader, sdk, out = ArgumentReader(), None, []
    for fragment in _fragments(raw, size):
        text = reader.feed(fragment)
        if reader.complete:
            break
        sdk = sdk or ExpressParser([a2ui._catalog(a2ui.HERMES_CATALOG_ID)], surface_id=SURFACE_ID).open_stream(
            wrapped=False)
        if text:
            out += [message for part in sdk.feed(text) for message in to_message_dicts(part.a2ui)]
    return out


@pytest.mark.parametrize("size", [3, 7, 20])
def test_an_express_card_streams_whole_messages_in_sdk_order_before_the_call_ends(size):
    from a2ui.utils import RendererState
    raw = json.dumps(_args(EXPRESS))

    stream, parts = _run(raw, size)

    assert stream.sent and len(parts) > 3
    messages = [message for part in parts for message in part["messages"]]
    assert messages == _reference(raw, size)  # nothing added, dropped or reordered
    assert messages[0]["createSurface"]["components"][0]["id"] == "root"  # the root first
    assert [part["seq"] for part in parts] == list(range(len(parts)))
    assert {(part["surface_id"], part["revision"]) for part in parts} == {(SURFACE_ID, 3)}
    # Every message is whole: a renderer holding the catalog accepts each one as it arrives.
    state = RendererState([a2ui._catalog(a2ui.HERMES_CATALOG_ID)])
    for message in messages:
        json.dumps(message)
        state.apply([message])
    # A half-written row never goes out: a row's text only ever grows by whole characters the model wrote.
    texts = [c["text"] for m in messages for c in (m.get("updateComponents") or {}).get("components", [])
             if c.get("id") == "r1"]
    assert texts and all("Managed: $1,900 a month, no ops work".startswith(text) for text in texts)


def test_a_direct_json_card_streams_with_the_gateways_surface_and_catalog_ids():
    stream, parts = _run(json.dumps(_args(DIRECT_JSON)), 9)

    messages = [message for part in parts for message in part["messages"]]
    assert stream.sent and messages
    assert messages[0]["createSurface"]["surfaceId"] == SURFACE_ID
    assert messages[0]["createSurface"]["catalogId"] == a2ui.HERMES_CATALOG_ID  # not the model's own
    assert {next(v for k, v in m.items() if k != "version")["surfaceId"] for m in messages} == {SURFACE_ID}
    assert any("updateComponents" in m for m in messages)  # the growing message streamed too


def test_direct_json_without_ids_streams_as_the_guidance_writes_it():
    source = json.dumps([{"version": "1.0", "createSurface": {"components": [
        {"id": "root", "component": "Text", "text": "Hello"}]}},
        {"version": "1.0", "updateComponents": {"components": [{"id": "root", "component": "Text", "text": "Hi"}]}}])

    _stream, parts = _run(json.dumps(_args(source)), 5)

    assert parts and parts[0]["messages"][0]["createSurface"]["surfaceId"] == SURFACE_ID


def test_source_written_before_the_name_waits_for_it():
    asked = []
    raw = json.dumps({"a2ui": EXPRESS, "name": "plans", "title": "Plans", "fallback_text": "Three plans."})
    stream = SurfaceStream("ui_render", "call_1", lambda name: asked.append(name) or TARGET, clock=_Clock(1.0))
    cut = raw.index('"name"')

    before = [part for fragment in _fragments(raw[:cut], 6) for part in stream.feed(fragment)]
    assert before == [] and asked == []
    after = [part for fragment in _fragments(raw[cut:], 6) for part in stream.feed(fragment)]

    assert asked == ["plans"]
    # The buffered source went out once the name was known, while title and fallback_text were still arriving.
    assert after and after[0]["surface_id"] == SURFACE_ID and "createSurface" in after[0]["messages"][0]


def test_a_call_delivered_in_one_piece_sends_nothing():
    stream, parts = _run(json.dumps(_args(EXPRESS)), 1_000_000)
    assert parts == [] and not stream.sent


def test_a_call_that_cannot_draw_is_not_streamed():
    stream, parts = _run(json.dumps(_args(EXPRESS)), 5, resolve=lambda _name: None)
    assert parts == [] and not stream.sent


def test_parts_are_batched_at_most_every_50_ms():
    raw = json.dumps(_args(EXPRESS))
    clock = _Clock(0.0)
    stream = SurfaceStream("ui_render", "call_1", lambda _name: TARGET, clock=clock)
    sent = []
    for fragment in _fragments(raw, 4):
        clock.now += 0.01  # five fragments per batch interval
        sent += [(clock.now, part) for part in stream.feed(fragment)]

    times = [at for at, _part in sent]
    assert len(sent) >= 2 and all(b - a >= BATCH_SECONDS - 1e-9 for a, b in pairwise(times))
    every = [message for _at, part in sent for message in part["messages"]]
    assert every == _reference(raw, 4)[:len(every)]  # batched, still in order, nothing lost between batches


def test_size_hint_comes_with_a_part_when_the_structure_changes_it():
    _stream, parts = _run(json.dumps(_args(EXPRESS)), 5)
    hints = [part["size_hint"] for part in parts if "size_hint" in part]
    assert hints and all(a != b for a, b in pairwise(hints))
    assert hints[-1]["v"] == 1


def test_the_data_argument_written_first_fills_the_data_model():
    source = '$/total = 1\nroot = Metric("Total", formatNumber($/total), provenance="measured", unit="count", as_of="now")\nother = Text("x")'
    raw = json.dumps({"name": "plans", "data": '{"total": 42}', "a2ui": source, "title": "T"})
    _stream, parts = _run(raw, 4)
    create = next(m["createSurface"] for part in parts for m in part["messages"] if "createSurface" in m)
    assert create["dataModel"]["total"] == 42


@pytest.mark.parametrize("source, streams", [
    ("```\n" + EXPRESS + "\n```", True),
    ("<a2ui>" + EXPRESS + "</a2ui>", False),
])
def test_a_fenced_source_streams_and_a_tagged_one_waits_for_the_snapshot(source, streams):
    stream, parts = _run(json.dumps(_args(source)), 6)
    assert bool(parts) is streams and stream.sent is streams


def test_a_payload_past_the_limit_stops_streaming():
    stream = SurfaceStream("ui_render", "call_1", lambda _name: TARGET, clock=_Clock(1.0), max_bytes=600)
    parts = [part for fragment in _fragments(json.dumps(_args(EXPRESS)), 5) for part in stream.feed(fragment)]
    total = sum(len(json.dumps(m, separators=(",", ":"))) for part in parts for m in part["messages"])
    assert total <= 600


# ── a version 1 viewer: the same rule as the snapshot (hermes-catalog-v1-1) ──────────────

V1_TARGET = (SURFACE_ID, 3, a2ui.HERMES_V1_CATALOG_ID)
_V1_1_KEYS = ("provenance", "unit", "as_of", "interval", "level", "relayout", "frames")
HONEST_EXPRESS = (
    'root = Card(Column([forecast, p95, notes]))\n'
    'forecast = Chart("line", [{name: "Actual", points: [{x: 1, y: 40}, {x: 2, y: 44}]}, {name: "Forecast", '
    'provenance: "estimated", level: 0.9, points: [{x: 3, y: 51, interval: {lo: 47, hi: 55}}]}], '
    '"Cost rose from $40 to $44; the forecast is about $51.", provenance="measured", unit="USD", '
    'as_of="2026-11-28T08:00:00Z")\n'
    'p95 = Metric("p95", "230 ms", provenance="measured", unit="ms", as_of="2026-12-07T14:02:00Z")\n'
    'notes = Text("The forecast assumes the current growth holds through the quarter.")')
HONEST_JSON = json.dumps([
    {"version": "1.0", "createSurface": {"components": [
        {"id": "root", "component": "Card", "child": "col"},
        {"id": "col", "component": "Column", "children": ["p95", "spark", "notes"]}]}},
    {"version": "1.0", "updateComponents": {"components": [
        {"id": "p95", "component": "Metric", "label": "p95", "value": "230 ms",
         "provenance": "measured", "unit": "ms", "as_of": "2026-12-07T14:02:00Z"},
        {"id": "spark", "component": "Sparkline", "values": [1, 2, 3],
         "provenance": "measured", "unit": "ms", "as_of": "2026-12-07T14:02:00Z"},
        {"id": "notes", "component": "Text", "text": "Latency held steady all week."}]}}])


def _snapshot_components(source: str, catalog_id: str) -> dict[str, dict]:
    compiled = a2ui.compile_surface(source, surface_id=SURFACE_ID, catalog_id=catalog_id)
    return {c["id"]: c for c in a2ui._components(compiled.messages)}


@pytest.mark.parametrize("source", [HONEST_EXPRESS, HONEST_JSON], ids=["express", "direct_json"])
@pytest.mark.parametrize("size", [5, 11])
def test_a_v1_viewer_gets_streamed_parts_with_what_1_1_added_dropped_as_the_snapshot_does(source, size):
    from a2ui.utils import RendererState
    raw = json.dumps(_args(source))

    stream, parts = _run(raw, size, resolve=lambda _name: V1_TARGET)

    messages = [message for part in parts for message in part["messages"]]
    assert stream.sent and messages
    assert messages[0]["createSurface"]["catalogId"] == a2ui.HERMES_V1_CATALOG_ID
    text = json.dumps(messages)
    assert not any(f'"{key}"' in text for key in _V1_1_KEYS)
    # The stream reached the components that name 1.1 fields: it did not abort at the first one.
    streamed = {c["id"]: c for m in messages for c in (m.get("createSurface") or m.get("updateComponents"))["components"]}
    assert {"p95", "notes"} <= set(streamed)
    # Each component, as last streamed, is what the snapshot holds for it, at the size it had reached.
    snapshot = _snapshot_components(source, a2ui.HERMES_V1_CATALOG_ID)
    assert set(streamed["p95"]) == set(snapshot["p95"])
    # A renderer that holds version 1 only accepts every part as it arrives.
    state = RendererState([a2ui._catalog(a2ui.HERMES_V1_CATALOG_ID)])
    for message in messages:
        state.apply([message])


# The Sequence is not the last statement or message: the last one is only complete in the snapshot.
SEQUENCE_EXPRESS = (
    'root = Card(Column([intro, flow, outro]))\n'
    'intro = Text("How a turn moves between the phone, the gateway and the model.")\n'
    'flow = Sequence([{id: "phone", label: "Phone"}, {id: "gw", label: "Gateway"}], [{from: "phone", to: "gw", '
    'label: "prompt"}, {from: "gw", to: "phone", label: "reply", kind: "reply"}], "The phone asks; the gateway '
    'answers.")\n'
    'outro = Text("The reply streams back while the model writes it.")')
SEQUENCE_JSON = json.dumps([
    {"version": "1.0", "createSurface": {"components": [
        {"id": "root", "component": "Card", "child": "col"},
        {"id": "col", "component": "Column", "children": ["intro", "flow", "outro"]},
        {"id": "intro", "component": "Text", "text": "How a turn moves between the phone and the gateway."}]}},
    {"version": "1.0", "updateComponents": {"components": [
        {"id": "flow", "component": "Sequence", "summary": "The phone asks; the gateway answers.",
         "actors": [{"id": "phone", "label": "Phone"}, {"id": "gw", "label": "Gateway"}],
         "messages": [{"from": "phone", "to": "gw", "label": "prompt"}]}]}},
    {"version": "1.0", "updateComponents": {"components": [
        {"id": "outro", "component": "Text", "text": "The reply streams back while the model writes it."}]}}])


@pytest.mark.parametrize("source", [SEQUENCE_EXPRESS, SEQUENCE_JSON], ids=["express", "direct_json"])
@pytest.mark.parametrize("size", [5, 64])
def test_a_v1_viewer_is_never_streamed_a_sequence(source, size):
    stream, parts = _run(json.dumps(_args(source)), size, resolve=lambda _name: V1_TARGET)

    streamed = [c for part in parts for m in part["messages"]
                for c in (m.get("createSurface") or m.get("updateComponents") or {}).get("components", ())]
    assert all(c["component"] != "Sequence" for c in streamed)
    assert stream._dead  # the compile refuses the call; the parts already sent are withdrawn with it
    # A version 1.1 viewer gets it.
    _stream, parts = _run(json.dumps(_args(source)), size)
    assert any(c["component"] == "Sequence" for part in parts for m in part["messages"]
               for c in (m.get("createSurface") or m.get("updateComponents") or {}).get("components", ()))


def test_a_v1_1_viewer_still_gets_the_honesty_fields_streamed():
    _stream, parts = _run(json.dumps(_args(HONEST_EXPRESS)), 7)
    streamed = {c["id"]: c for part in parts for m in part["messages"]
                for c in (m.get("createSurface") or m.get("updateComponents"))["components"]}
    assert streamed["p95"]["provenance"] == "measured" and streamed["forecast"]["series"][1]["level"] == 0.9


# ── the guidance's own examples stream (hermes-agent-dc5.25) ────────────────────────────

def _guide_express() -> str:
    from tools.ui_render_tool import A2UI_GUIDE
    return "\n".join(line.strip() for line in A2UI_GUIDE.split("Rules:")[0].splitlines()[1:] if line.strip())


def _guide_direct_json() -> str:
    from ui_surfaces.guidance import DIRECT_JSON_GUIDANCE
    return DIRECT_JSON_GUIDANCE[DIRECT_JSON_GUIDANCE.index("[{"):]


def _last_component(source: str) -> str:
    """The text of the source's last component as written: its last Express statement, or the JSON of the
    last component of its last message."""
    if source.startswith("["):
        last = json.loads(source)[-1]
        body = next(v for k, v in last.items() if k != "version")
        return next(text for seps in ((",", ":"), (", ", ": "))
                    if (text := json.dumps(body["components"][-1], separators=seps)) in source)
    return source.splitlines()[-1]


def _first_part_at(source: str, size: int) -> tuple[int | None, int, list[dict]]:
    """Where, in the call's argument text, the first part went out (the end of the fragment that produced it),
    where the source's last component starts, and every part."""
    raw = json.dumps(_args(source))
    last_starts = raw.index(json.dumps(_last_component(source))[1:-1])
    stream = SurfaceStream("ui_render", "call_1", lambda _name: TARGET, clock=_Clock(1.0))
    first, parts = None, []
    for start in range(0, len(raw), size):
        sent = stream.feed(raw[start:start + size])
        if sent and first is None:
            first = start + size
        parts += sent
    return first, last_starts, parts


@pytest.mark.parametrize("example", [_guide_express, _guide_direct_json], ids=["express", "direct_json"])
@pytest.mark.parametrize("size", [4, 16])
def test_the_guidance_example_draws_its_root_before_its_last_component_is_written(example, size):
    source = example()
    a2ui.compile_surface(source, surface_id=SURFACE_ID)  # the example is a valid card

    first, last_starts, parts = _first_part_at(source, size)

    assert first is not None and first <= last_starts  # the card started while the model was still writing
    create = parts[0]["messages"][0]["createSurface"]
    assert create["components"][0]["id"] == "root" and create["dataModel"]  # the root, with its starting values


@pytest.mark.parametrize("source", [
    # The order the guidance asked for before: root last in Express, everything in one createSurface in JSON.
    '$/sum = 5\nsum = Metric("Sum", formatNumber($/sum), provenance="measured", unit="count", as_of="x")\n'
    'root = Card(sum)',
    json.dumps([{"version": "1.0", "createSurface": {"components": [
        {"id": "root", "component": "Card", "child": "sum"},
        {"id": "sum", "component": "Metric", "label": "Sum", "value": "5", "provenance": "measured",
         "unit": "count", "as_of": "x"}], "dataModel": {"sum": 5}}}]),
], ids=["express_root_last", "direct_json_one_create"])
def test_the_old_order_draws_nothing_until_the_last_component_is_written(source):
    first, last_starts, _parts = _first_part_at(source, 4)
    assert first is None or first > last_starts
