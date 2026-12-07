"""The gateway's check of a Vega-Lite view for the trusted page (openspec hermes-catalog-v1-1, C3-D9, task 7.5,
requirement "Complex statistical views open in a trusted Vega-Lite view"): data inline only, nothing that reaches
outside the view, the honesty fields of a Chart. The fixtures under ``vega_lite/`` are shared with the app's page."""

import json
import socket

import pytest

from tests.ui_surfaces.conftest import FIXTURES, load
from ui_surfaces import vega_lite

ROWS = [{"suite": "parse", "ms": 41}, {"suite": "render", "ms": 120}]
BARS = {"data": {"values": ROWS}, "mark": "bar",
        "encoding": {"x": {"field": "ms", "type": "quantitative"}, "y": {"field": "suite", "type": "nominal"}}}
HONEST = {"provenance": "measured", "unit": "ms", "as_of": "2026-12-07T14:02:00Z"}


@pytest.fixture(autouse=True)
def _no_sockets(monkeypatch):
    """The check loads nothing: any connect fails the test."""
    def refuse(*_args, **_kwargs):
        raise AssertionError("the Vega-Lite check opened a socket")
    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket.socket, "connect_ex", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)


def codes(spec: dict, **wrapper) -> list[str]:
    return [code for code, _text in vega_lite.problems({**HONEST, **wrapper, "spec": spec})]


def first(spec: dict, **wrapper) -> tuple[str, str]:
    with pytest.raises(vega_lite.VegaLiteError) as caught:
        vega_lite.check({**HONEST, **wrapper, "spec": spec})
    return caught.value.code, caught.value.messages[0]


FIXTURE_NAMES = sorted(p.relative_to(FIXTURES).as_posix() for p in (FIXTURES / "vega_lite").glob("*.json"))


@pytest.mark.parametrize("name", FIXTURE_NAMES)
def test_each_fixture_gets_the_answer_it_records(name):
    fixture = load(name)
    if fixture["expect"]["ok"]:
        assert vega_lite.check(fixture["payload"]) == fixture["payload"]
        return
    with pytest.raises(vega_lite.VegaLiteError) as caught:
        vega_lite.check(fixture["payload"])
    assert caught.value.code == fixture["expect"]["reason"]
    assert " ".join(caught.value.messages) == fixture["expect"]["error"]
    assert all(len(message) <= 400 for message in caught.value.messages)


def test_the_fixtures_cover_the_spec_scenarios():
    names = {name.split("/")[1] for name in FIXTURE_NAMES}
    assert {"valid_faceted_benchmarks.json", "invalid_data_url.json"} <= names
    assert load("vega_lite/invalid_data_url.json")["expect"]["reason"] == "remote_data"
    assert "facet" in load("vega_lite/valid_faceted_benchmarks.json")["payload"]["spec"]


# ── data is inline ────────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("spec", [
    {**BARS, "data": {"url": "bench.csv"}},
    {**BARS, "data": {"url": "https://example.com/bench.json", "format": {"type": "json"}}},
    {"layer": [BARS, {**BARS, "data": {"url": "//cdn.example.com/x.json"}}]},
    {"hconcat": [{"vconcat": [{**BARS, "data": {"url": "x.json"}}]}]},
    {**BARS, "transform": [{"lookup": "suite", "from": {"data": {"url": "s.csv"}, "key": "suite"}}]},
    {**BARS, "encoding": {**BARS["encoding"], "url": {"field": "suite"}}},
    {**BARS, "config": {"background": "url(https://example.com/a.png)"}},
    {**BARS, "title": "https://example.com/report"},
    {**BARS, "transform": [{"calculate": "'data:text/html,hi'", "as": "x"}]},
], ids=["data_url", "data_url_format", "layer_url", "nested_concat_url", "lookup_url", "url_channel", "css_url",
        "address_title", "address_in_expression"])
def test_nothing_is_loaded_from_an_address(spec):
    assert first(spec)[0] == "remote_data"


def test_inline_rows_may_hold_addresses_as_data():
    rows = [{"page": "https://example.com/a", "visits": 3}, {"page": "data:,x", "visits": 1}]
    vega_lite.check({**HONEST, "spec": {**BARS, "data": {"values": rows}}})


@pytest.mark.parametrize("data", [
    {"values": "suite,ms\nparse,41", "format": {"type": "csv"}},
    {"sequence": {"start": 0, "stop": 10, "as": "x"}},
    {"sphere": True},
    {"graticule": {"step": [15, 15]}},
], ids=["inline_csv", "sequence", "sphere", "graticule"])
def test_inline_text_and_generators_are_data_too(data):
    vega_lite.check({**HONEST, "spec": {**BARS, "data": data}})


def test_a_named_data_source_must_be_a_top_level_dataset():
    assert first({**BARS, "data": {"name": "bench"}})[0] == "invalid_spec"
    vega_lite.check({**HONEST, "spec": {**BARS, "datasets": {"bench": ROWS}, "data": {"name": "bench"}}})
    nested = {"datasets": {"bench": ROWS}, "layer": [{**BARS, "datasets": {"x": ROWS}}]}
    assert "on the top view only" in first(nested)[1]


def test_rows_and_bytes_are_bounded():
    many = [{"suite": "s", "ms": 1}] * (vega_lite.MAX_ROWS + 1)
    assert first({**BARS, "data": {"values": many}})[0] == "too_large"
    vega_lite.check({**HONEST, "spec": {**BARS, "data": {"values": many[:-1]}}})
    with pytest.raises(vega_lite.VegaLiteError) as caught:
        vega_lite.check({**HONEST, "spec": BARS}, max_bytes=200)
    assert caught.value.code == "too_large"


# ── nothing reaches outside the view ──────────────────────────────────────────────────────

@pytest.mark.parametrize("spec, sentence", [
    ({**BARS, "mark": "image"}, "mark is image"),
    ({**BARS, "mark": {"type": "image", "width": 20}}, "mark is image"),
    ({**BARS, "encoding": {**BARS["encoding"], "href": {"field": "suite"}}}, "leave the view"),
    ({**BARS, "mark": {"type": "bar", "href": "x"}}, "leave the view"),
    ({**BARS, "usermeta": {"embedOptions": {}}}, "embeds the view"),
    ({**BARS, "params": [{"name": "s", "select": {"type": "interval", "on": "window:mousemove"}}]}, "'window'"),
    ({**BARS, "params": [{"name": "s", "select": {"type": "point", "on": "document:click"}}]}, "'document'"),
    ({**BARS, "params": [{"name": "s", "select": {"type": "point", "on": "#toolbar:click"}}]}, "'#toolbar'"),
    ({**BARS, "params": [{"name": "s", "select": {"type": "interval",
                                                   "on": "[mousedown, window:mouseup] > window:mousemove"}}]},
     "'window'"),
    ({**BARS, "params": [{"name": "s", "select": {"type": "point", "on": {"source": "window", "type": "click"}}}]},
     "'window'"),
    ({**BARS, "params": [{"name": "s", "select": {"type": "point", "clear": "window:dblclick"}}]}, "'window'"),
    ({**BARS, "params": [{"name": "c", "value": 1, "bind": {"input": "range", "element": "#c"}}]}, "outside the view"),
    ({**BARS, "params": [{"name": "c", "value": 1, "bind": {"element": "#c"}}]}, "outside the view"),
    ({**BARS, "params": [{"name": "c", "value": 1, "bind": "window"}]}, "outside the view"),
    ({**BARS, "transform": [{"calculate": "window.location.href", "as": "x"}]}, "'window'"),
    ({**BARS, "transform": [{"filter": "document.cookie != ''"}]}, "'document'"),
    ({**BARS, "params": [{"name": "p", "expr": "eval('1')"}]}, "'eval'"),
    ({**BARS, "encoding": {**BARS["encoding"], "color": {"condition": {"test": "constructor", "value": "red"},
                                                         "value": "blue"}}}, "'constructor'"),
    ({**BARS, "params": [{"name": "s", "select": {"type": "point", "on": "click[window.x]"}}]}, "'window'"),
    ({**BARS, "signals": [{"name": "s"}]}, "Vega, not Vega-Lite"),
], ids=lambda value: value if isinstance(value, str) else None)
def test_nothing_reaches_outside_the_view(spec, sentence):
    code, message = first(spec)
    assert code == "outside_view" and sentence in message, message


@pytest.mark.parametrize("params", [
    [{"name": "span", "select": {"type": "interval", "encodings": ["x"]}}],
    [{"name": "span", "select": {"type": "interval", "on": "[mousedown, mouseup] > mousemove", "clear": "dblclick"}}],
    [{"name": "hit", "select": {"type": "point", "on": "rect:click", "clear": False}}],
    [{"name": "hit", "select": {"type": "point", "on": "@bars:mouseover"}}],
    [{"name": "hit", "select": {"type": "point", "on": "view:click, scope:mouseover"}}],
    [{"name": "hit", "select": {"type": "point", "on": {"type": "click", "markname": "bars"}}}],
    [{"name": "pick", "select": {"type": "point", "fields": ["suite"]}, "bind": "legend"}],
    [{"name": "pick", "select": {"type": "point", "fields": ["suite"]}, "bind": {"legend": "dblclick"}}],
    [{"name": "zoom", "select": "interval", "bind": "scales"}],
    [{"name": "cut", "value": 50, "bind": {"input": "range", "min": 0, "max": 150, "step": 1}}],
    [{"name": "half", "expr": "cut / 2"}],
], ids=["brush", "brush_events", "mark_type_source", "named_mark", "view_and_scope", "object_stream",
        "legend", "legend_events", "scales", "input_widget", "expr_param"])
def test_selections_and_widgets_inside_the_view_are_accepted(params):
    vega_lite.check({**HONEST, "spec": {**BARS, "name": "bars", "params": params}})


# ── a closed allowlist ────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("spec, sentence", [
    ({**BARS, "mark": "violin"}, "is not a Vega-Lite mark"),
    ({**BARS, "marks": [{"type": "rect"}], "scales": []}, "that is a Vega spec"),
    ({**BARS, "projectionX": 1}, "projectionX"),
    ({**BARS, "$schema": "https://vega.github.io/schema/vega/v5.json"}, "names Vega-Lite"),
    ({**BARS, "$schema": "https://evil.example.com/vega-lite/v5.json"}, "names Vega-Lite"),
    ({"data": {"values": ROWS}}, "draws nothing"),
    ({**BARS, "layer": "bars"}, "list of views"),
    ({**BARS, "data": {"values": [{"__proto__": {"x": 1}}]}}, "'__proto__'"),
    ({**BARS, "encoding": {"x": {"field": "ms", "prototype": 1}}}, "'prototype'"),
], ids=["unknown_mark", "vega_spec", "unknown_view_key", "vega_schema", "foreign_schema", "draws_nothing",
        "layer_not_a_list", "proto_in_rows", "proto_key"])
def test_the_allowlist_is_closed(spec, sentence):
    code, message = first(spec)
    assert code == "invalid_spec" and sentence in message, message


def test_vega_lite_5_and_6_schemas_are_accepted_and_never_loaded():
    for schema in ("https://vega.github.io/schema/vega-lite/v5.json", "https://vega.github.io/schema/vega-lite/v5.20.1.json",
                   "https://vega.github.io/schema/vega-lite/v6.json"):
        vega_lite.check({**HONEST, "spec": {**BARS, "$schema": schema}})


def test_depth_and_view_count_are_bounded():
    deep: dict = {"field": "ms"}
    for _ in range(vega_lite.MAX_DEPTH + 2):
        deep = {"condition": deep}
    assert "nested deeper" in first({**BARS, "encoding": {"x": deep}})[1]
    layers = {"layer": [BARS] * vega_lite.MAX_VIEWS}
    assert "views; the most is" in first(layers)[1]
    vega_lite.check({**HONEST, "spec": {"layer": [BARS] * (vega_lite.MAX_VIEWS - 1)}})


# ── the honesty fields of a Chart ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("field", ["provenance", "unit", "as_of"])
def test_each_honesty_field_is_required(field):
    payload = {**HONEST, "spec": BARS}
    vega_lite.check(payload)
    del payload[field]
    with pytest.raises(vega_lite.VegaLiteError) as caught:
        vega_lite.check(payload)
    assert caught.value.code == "missing_provenance" and f"has no {field}." in caught.value.messages[0]


@pytest.mark.parametrize("wrapper", [
    {"provenance": "guessed"}, {"unit": "x" * 25}, {"as_of": "x" * 41}, {"unit": 3}, {"extra": True},
], ids=["provenance", "long_unit", "long_as_of", "unit_type", "extra_key"])
def test_honesty_values_and_the_wrapper_are_checked(wrapper):
    assert first(BARS, **wrapper)[0] == "invalid_spec"


def test_a_payload_that_is_not_a_wrapped_spec_is_refused():
    for payload in (None, [], "spec", {**HONEST}, {**HONEST, "spec": "bars"}):
        with pytest.raises(vega_lite.VegaLiteError) as caught:
            vega_lite.check(payload)
        assert caught.value.code == "invalid_spec"


def test_the_most_serious_problem_names_the_refusal():
    spec = {**BARS, "data": {"url": "x.csv"}, "mark": "violin", "usermeta": {}}
    assert codes(spec, provenance=None) == ["remote_data", "outside_view", "missing_provenance", "invalid_spec"]
    assert json.dumps(vega_lite.problems({**HONEST, "spec": BARS})) == "[]"
