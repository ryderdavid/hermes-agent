"""Hermes catalog 1.1 (openspec hermes-catalog-v1-1): one additive bump over version 1, the honesty fields
on Chart, Metric and Sparkline, the chart-fit checks, and validation against the catalog the viewers share."""

import json
import socket

import pytest

from tests.ui_surfaces.conftest import load
from ui_surfaces import a2ui, catalog_checks

SID = "s_aaaaaaaaaaaa"
HONEST = {"provenance": "measured", "unit": "ms", "as_of": "2026-12-07T14:02:00Z"}
QUANTITATIVE = {
    "Chart": {"kind": "bar", "series": [{"name": "A", "points": [{"x": "a", "y": 1}]}], "summary": "One bar."},
    "Metric": {"label": "p95", "value": "230 ms"},
    "Sparkline": {"values": [1, 2, 3]},
}


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise OSError("tests make no network connections")
    monkeypatch.setattr(socket.socket, "connect", refuse)


def _json(*components: dict) -> str:
    return json.dumps([{"version": "1.0", "createSurface": {"surfaceId": "x", "components": list(components)}}])


def compile_json(*components: dict, catalog: str = a2ui.HERMES_CATALOG_ID) -> a2ui.Compiled:
    return a2ui.compile_surface(_json(*components), surface_id=SID, catalog_id=catalog)


def refusal(*components: dict, catalog: str = a2ui.HERMES_CATALOG_ID) -> a2ui.A2uiError:
    with pytest.raises(a2ui.A2uiError) as caught:
        compile_json(*components, catalog=catalog)
    return caught.value


def chart(series: list, kind: str = "line", **extra) -> dict:
    return {"id": "root", "component": "Chart", "kind": kind, "series": series, "summary": "s", **HONEST, **extra}


# ── one bump, additive ────────────────────────────────────────────────────────────────────

def test_the_catalog_is_version_1_1_and_version_1_is_kept_frozen_beside_it():
    current = json.loads(a2ui.HERMES_CATALOG_PATH.read_text(encoding="utf-8"))
    frozen = json.loads(a2ui.HERMES_V1_CATALOG_PATH.read_text(encoding="utf-8"))
    assert current["catalogId"] == current["$id"] == a2ui.HERMES_CATALOG_ID
    assert a2ui.HERMES_CATALOG_ID.endswith("hermes/v1.1/catalog.json")
    assert frozen["catalogId"] == frozen["$id"] == a2ui.HERMES_V1_CATALOG_ID
    assert a2ui.HERMES_V1_CATALOG_ID.endswith("hermes/v1/catalog.json")
    assert a2ui.known_catalog_ids()[:2] == (a2ui.HERMES_CATALOG_ID, a2ui.HERMES_V1_CATALOG_ID)


def _props(spec: dict) -> dict:
    return (spec["allOf"][-1] if "allOf" in spec else spec)["properties"]


def test_version_1_1_removes_and_renames_nothing_and_keeps_every_express_position():
    """Express arguments are positional in property order, so 1.1 only appends properties."""
    current = json.loads(a2ui.HERMES_CATALOG_PATH.read_text(encoding="utf-8"))
    frozen = json.loads(a2ui.HERMES_V1_CATALOG_PATH.read_text(encoding="utf-8"))
    assert set(frozen["components"]) <= set(current["components"])
    assert set(frozen["functions"]) <= set(current["functions"])
    for name, spec in frozen["components"].items():
        old, new = [key for key in _props(spec) if key != "weight"], list(_props(current["components"][name]))
        assert new[:len(old)] == old, name
        assert set(spec.get("required", ())) <= set(current["components"][name].get("required", ())), name


def test_version_1_1_adds_the_honesty_fields_the_interval_and_relayout():
    components = json.loads(a2ui.HERMES_CATALOG_PATH.read_text(encoding="utf-8"))["components"]
    for name in QUANTITATIVE:
        props = components[name]["properties"]
        assert {"provenance", "unit", "as_of"} <= set(components[name]["required"]), name
        assert props["provenance"]["enum"] == ["measured", "estimated", "illustrative"]
        assert (props["unit"]["minLength"], props["unit"]["maxLength"]) == (1, 24)
        assert (props["as_of"]["minLength"], props["as_of"]["maxLength"]) == (1, 40)
    series = components["Chart"]["properties"]["series"]["oneOf"][0]["items"]["properties"]
    assert series["provenance"]["enum"] == ["measured", "estimated", "illustrative"]
    assert series["points"]["oneOf"][0]["items"]["properties"]["interval"]["required"] == ["lo", "hi"]
    assert components["Diagram"]["properties"]["relayout"]["type"] == "boolean"


# ── honesty fields (task 1.1) ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("field", ["provenance", "unit", "as_of"])
@pytest.mark.parametrize("kind", sorted(QUANTITATIVE))
def test_a_v1_1_component_without_each_honesty_field_is_refused_naming_it(kind, field):
    component = {"id": "root", "component": kind, **QUANTITATIVE[kind], **HONEST}
    compile_json(component)  # complete, it is accepted
    del component[field]

    error = refusal(component)

    assert error.code == "missing_provenance" and f"has no {field}." in error.messages[0]
    assert all(len(message) <= 400 for message in error.messages)


@pytest.mark.parametrize("kind, source", [
    ("Chart", 'root = Chart("bar", [{name: "A", points: [{x: "a", y: 1}]}], "One bar.")'),
    ("Metric", 'root = Metric("p95", "230 ms")'),
    ("Sparkline", 'root = Sparkline([1, 2, 3], "p95", "3 ms")'),
])
def test_express_without_provenance_is_refused_the_same_way(kind, source):
    with pytest.raises(a2ui.A2uiError) as caught:
        a2ui.compile_surface(source, surface_id=SID)
    assert caught.value.code == "missing_provenance"
    assert caught.value.messages[0].startswith(f"{kind} 'root' has no provenance, unit or as_of.")
    # Word for word what the same component written as JSON is refused with.
    component = {"id": "root", "component": kind, **QUANTITATIVE[kind]}
    assert caught.value.messages == refusal(component).messages


def test_an_express_refusal_names_every_missing_honesty_field_of_every_component():
    source = ('root = Column([a, b, c])\n'
              'a = Metric("p95", "230 ms", unit="ms")\n'
              'b = Sparkline([1, 2, 3], provenance="measured", unit="ms")\n'
              'c = Metric("p50", "120 ms", provenance="measured", unit="ms", as_of="2026-12-07")')
    with pytest.raises(a2ui.A2uiError) as caught:
        a2ui.compile_surface(source, surface_id=SID)
    assert caught.value.code == "missing_provenance"
    assert [message.split(". ")[0] for message in caught.value.messages] == [
        "Metric 'a' has no provenance or as_of", "Sparkline 'b' has no as_of"]


def test_empty_or_invalid_honesty_values_are_refused():
    metric = {"id": "root", "component": "Metric", **QUANTITATIVE["Metric"], **HONEST}
    assert refusal({**metric, "unit": ""}).code == "missing_provenance"
    assert refusal({**metric, "provenance": "guessed"}).code == "invalid_payload"
    assert refusal({**metric, "unit": "x" * 25}).code == "invalid_payload"
    assert refusal({**metric, "as_of": "x" * 41}).code == "invalid_payload"


@pytest.mark.parametrize("name", ["valid_metric_card", "valid_sparkline", "valid_chart_line", "valid_chart_pie",
                                  "valid_follow_up_card", "valid_calculator"])
def test_a_v1_fixture_still_validates_under_the_v1_id(name):
    fixture = load(f"render/{name}.json")
    args = fixture["tool_args"]
    assert fixture["envelope"]["catalog_id"] == a2ui.HERMES_V1_CATALOG_ID

    compiled = a2ui.compile_surface(args["a2ui"], surface_id=fixture["surface_id"], catalog_id=a2ui.HERMES_V1_CATALOG_ID)

    assert compiled.payload == fixture["envelope"]["payload"]
    with pytest.raises(a2ui.A2uiError) as caught:  # the same call is not a 1.1 card
        a2ui.compile_surface(args["a2ui"], surface_id=fixture["surface_id"])
    assert caught.value.code == "missing_provenance"


def test_a_v1_viewer_gets_what_1_1_added_dropped_so_its_payload_is_version_1():
    forecast = load("render/valid_chart_forecast_v1_1.json")
    v1 = a2ui.compile_surface(forecast["tool_args"]["a2ui"], surface_id=SID, catalog_id=a2ui.HERMES_V1_CATALOG_ID)
    (component,) = v1.messages[0]["createSurface"]["components"]
    text = json.dumps(component)
    assert v1.catalog_id == a2ui.HERMES_V1_CATALOG_ID
    assert not any(f'"{key}"' in text for key in ("provenance", "unit", "as_of", "interval", "level"))
    assert component["series"][1]["points"][0] == {"x": 4, "y": 55}
    tidy = load("render/valid_diagram_relayout_v1_1.json")["tool_args"]["a2ui"]
    diagram = a2ui.compile_surface(tidy, surface_id=SID, catalog_id=a2ui.HERMES_V1_CATALOG_ID)
    assert "relayout" not in diagram.messages[0]["createSurface"]["components"][0]
    # Version 1 still refuses what it never had.
    assert refusal({"id": "root", "component": "Metric", "label": "x", "value": "1", "foo": 1},
                   catalog=a2ui.HERMES_V1_CATALOG_ID).code == "invalid_payload"


# ── charts that do not fit (task 1.2) ─────────────────────────────────────────────────────

@pytest.mark.parametrize("kind", ["line", "scatter"])
def test_mixed_x_types_on_a_line_or_scatter_chart_are_refused_with_a_sentence(kind):
    mixed = [{"name": "A", "points": [{"x": 1, "y": 3}, {"x": "Tue", "y": 5}]}]
    error = refusal(chart(mixed, kind))
    assert error.code == "invalid_payload"
    assert error.messages == [f"A {kind} Chart puts every x on one numeric or category axis, so its x values are "
                              "all numbers or all text; this one mixes them. Use numbers throughout, or a bar chart "
                              "for categories."]
    across = [{"name": "A", "points": [{"x": 1, "y": 3}]}, {"name": "B", "points": [{"x": "Tue", "y": 5}]}]
    assert refusal(chart(across, kind)).code == "invalid_payload"
    compile_json(chart(mixed, "bar"))  # categories on a bar chart are fine


def test_more_than_12_pie_slices_are_refused_with_a_sentence():
    slices = [{"x": f"s{i}", "y": i} for i in range(13)]
    error = refusal(chart([{"name": "Spend", "points": slices}], "pie"))
    assert error.messages == ["A pie Chart takes at most 12 slices; series 'Spend' has 13. Use a bar chart or a "
                              "Table for more."]
    compile_json(chart([{"name": "Spend", "points": slices[:12]}], "pie"))


def test_an_interval_on_illustrative_data_is_refused_for_the_chart_or_the_series():
    banded = [{"name": "A", "points": [{"x": 1, "y": 2, "interval": {"lo": 1, "hi": 3}}]}]
    expected = ("Chart series 'A' is illustrative, so its points take no interval: an illustration has no "
                "measured spread. Remove the intervals, or mark the series estimated.")
    assert refusal(chart(banded, provenance="illustrative")).messages == [expected]
    assert refusal(chart([{**banded[0], "provenance": "illustrative"}])).messages == [expected]
    # An estimated series inside an illustrative chart may carry intervals; so may measured data.
    compile_json(chart([{**banded[0], "provenance": "estimated", "level": 0.9}], provenance="illustrative"))
    compile_json(chart(banded))


def test_an_interval_with_lo_above_hi_is_refused():
    error = refusal(chart([{"name": "A", "points": [{"x": 1, "y": 2, "interval": {"lo": 3, "hi": 1}}]}]))
    assert error.messages == ["Chart series 'A' has an interval with lo 3 above hi 1; lo is the lower bound and hi "
                              "the upper."]
    compile_json(chart([{"name": "A", "points": [{"x": 1, "y": 2, "interval": {"lo": 2, "hi": 2}}]}]))


def test_the_fit_checks_read_points_bound_to_the_data_model():
    bound = chart([{"name": "A", "points": {"@path": "/points"}}])
    data = {"points": [{"x": 1, "y": 1}, {"x": "b", "y": 2}]}
    assert catalog_checks.unfit_charts([bound], data) and not catalog_checks.unfit_charts([bound], {})
    with pytest.raises(a2ui.A2uiError):
        a2ui.compile_surface(_json(bound), surface_id=SID, data=data)


def test_the_checks_tolerate_any_shape_because_they_run_before_the_schema():
    odd = [{"component": "Chart", "series": "nope"}, {"component": "Chart", "series": [1, {"points": 3}]},
           {"component": "Chart", "kind": "line", "series": [{"points": [None, {"x": True}, {"interval": "x"}]}]},
           {"component": "Metric", "id": ["x"]}]
    assert catalog_checks.unfit_charts(odd, None) == []
    assert len(catalog_checks.missing_provenance(odd)) == 4


# ── frames and Sequence (tasks 5.1 and 6.1, hermes-agent-dc5.7) ───────────────────────────

ACTORS = [{"id": "app", "label": "App"}, {"id": "gw", "label": "Gateway"}]


def diagram(**extra) -> dict:
    return {"id": "root", "component": "Diagram", "summary": "A, then B.", "nodes": [
        {"id": "a", "label": "A"}, {"id": "b", "label": "B"}], "edges": [{"from": "a", "to": "b"}], **extra}


def sequence(messages=None, actors=None, **extra) -> dict:
    messages = messages or [{"from": "app", "to": "gw", "label": "prompt", "id": "ask"},
                            {"from": "gw", "to": "app", "label": "answer", "kind": "reply"}]
    return {"id": "root", "component": "Sequence", "actors": actors or ACTORS, "messages": messages,
            "summary": "The app asks; the gateway answers.", **extra}


def test_version_1_1_adds_frames_to_diagram_and_the_sequence_component():
    components = json.loads(a2ui.HERMES_CATALOG_PATH.read_text(encoding="utf-8"))["components"]
    for name, most in (("Diagram", 200), ("Sequence", 48)):  # every id the component can have
        frames = components[name]["properties"]["frames"]
        assert frames["maxItems"] == 12 and frames["items"]["required"] == ["highlight", "note"]
        assert frames["items"]["properties"]["note"]["maxLength"] == 160
        assert frames["items"]["properties"]["highlight"]["maxItems"] == most
        assert "frames" not in components[name]["required"]
    spec = components["Sequence"]
    assert spec["required"] == ["component", "actors", "messages", "summary"]
    props = spec["properties"]
    assert (props["actors"]["minItems"], props["actors"]["maxItems"]) == (2, 8)
    assert (props["messages"]["minItems"], props["messages"]["maxItems"]) == (1, 40)
    message = props["messages"]["items"]
    assert message["properties"]["kind"]["enum"] == ["sync", "async", "reply", "self"]
    assert message["required"] == ["from", "to", "label"]
    assert "Sequence" not in a2ui.component_names(a2ui.HERMES_V1_CATALOG_ID)


def test_the_frame_and_sequence_fixtures_compile_to_their_envelopes():
    for name in ("valid_diagram_frames_v1_1", "valid_sequence_v1_1"):
        fixture = load(f"render/{name}.json")
        assert fixture["envelope"]["catalog_id"] == a2ui.HERMES_CATALOG_ID
        compiled = a2ui.compile_surface(fixture["tool_args"]["a2ui"], surface_id=fixture["surface_id"])
        assert compiled.payload == fixture["envelope"]["payload"]
    (seq,) = load("render/valid_sequence_v1_1.json")["envelope"]["payload"]["messages"][0]["createSurface"]["components"]
    assert len(seq["actors"]) == 3 and len(seq["messages"]) == 6
    assert {m.get("kind", "sync") for m in seq["messages"]} == {"sync", "async", "reply", "self"}
    (flow,) = load("render/valid_diagram_frames_v1_1.json")["envelope"]["payload"]["messages"][0]["createSurface"]["components"]
    assert len(flow["frames"]) == 5


def test_a_frame_naming_an_id_that_does_not_exist_is_refused_naming_it():
    error = refusal(diagram(frames=[{"highlight": ["a"], "note": "First A."}, {"highlight": ["c", "b"], "note": "x"}]))
    assert error.code == "invalid_payload"
    assert error.messages == ["Diagram frames highlight ids that do not exist: c. A frame names node ids."]
    # A group id is no node: a Diagram frame highlights nodes.
    grouped = diagram(groups=[{"id": "g", "label": "G", "members": ["a"]}], frames=[{"highlight": ["g"], "note": "G."}])
    assert "do not exist: g." in refusal(grouped).messages[0]
    compile_json(diagram(frames=[{"highlight": ["a", "b"], "note": "Both."}]))

    error = refusal(sequence(frames=[{"highlight": ["ask", "nobody"], "note": "The ask."}]))
    assert error.messages == ["Sequence frames highlight ids that do not exist: nobody. A frame names actor ids and "
                              "message ids."]
    compile_json(sequence(frames=[{"highlight": ["gw"], "note": "The gateway."}, {"highlight": ["ask"], "note": "Ask."}]))


@pytest.mark.parametrize("frames", [
    [{"highlight": ["a"], "note": "n"}] * 13,
    [{"highlight": ["a"], "note": "x" * 161}],
    [{"highlight": [], "note": "n"}],
    [{"highlight": ["a"]}],
    [{"highlight": ["a"], "note": "n", "autoplay": True}],
], ids=["13_frames", "long_note", "no_ids", "no_note", "extra_key"])
def test_frames_are_bounded_by_the_schema(frames):
    assert refusal(diagram(frames=frames)).code == "invalid_payload"
    on_actors = json.loads(json.dumps(frames).replace('["a"]', '["app"]'))
    assert refusal(sequence(frames=on_actors)).code == "invalid_payload"


@pytest.mark.parametrize("component", [
    sequence(actors=ACTORS[:1], messages=[{"from": "app", "to": "app", "label": "x", "kind": "self"}]),
    sequence(actors=[{"id": f"a{i}", "label": "A"} for i in range(9)], messages=[{"from": "a0", "to": "a1", "label": "x"}]),
    sequence(messages=[{"from": "app", "to": "gw", "label": "x"}] * 41),
    {**sequence(), "messages": []},
    sequence(messages=[{"from": "app", "to": "gw", "label": "x", "kind": "callback"}]),
    sequence(messages=[{"from": "app", "to": "gw", "label": "x", "x": 10}]),
    {key: value for key, value in sequence().items() if key != "summary"},
    sequence(messages=[{"from": "app", "to": "gw"}]),
], ids=["one_actor", "nine_actors", "41_messages", "no_messages", "bad_kind", "coordinates", "no_summary", "no_label"])
def test_a_sequence_outside_its_schema_is_refused(component):
    assert refusal(component).code == "invalid_payload"


def test_a_sequence_names_actors_that_exist_with_unique_ids():
    error = refusal(sequence(messages=[{"from": "app", "to": "db", "label": "query"}]))
    assert error.messages == ["Sequence messages name actors that do not exist: db."]
    error = refusal(sequence(messages=[{"from": "app", "to": "gw", "label": "a", "id": "gw"},
                                       {"from": "app", "to": "gw", "label": "b", "id": "m"},
                                       {"from": "gw", "to": "app", "label": "c", "id": "m"}]))
    assert error.messages == ["Sequence ids must be unique across actors and messages; repeated: gw, m."]


def test_a_self_message_has_the_same_sender_and_receiver_and_only_it():
    for message in ({"from": "app", "to": "gw", "label": "think", "kind": "self"},
                    {"from": "app", "to": "app", "label": "think"},
                    {"from": "app", "to": "app", "label": "think", "kind": "async"}):
        error = refusal(sequence(messages=[message]))
        assert error.code == "invalid_payload" and "a 'self' message has the same 'from' and 'to'" in error.messages[0]
    compile_json(sequence(messages=[{"from": "app", "to": "app", "label": "think", "kind": "self"}]))


@pytest.mark.parametrize("form", ["express", "json"])
def test_a_v1_only_viewer_is_never_sent_a_sequence_and_the_model_is_told_what_to_draw(form):
    source = (load("render/valid_sequence_v1_1.json")["tool_args"]["a2ui"] if form == "express" else _json(sequence()))
    with pytest.raises(a2ui.A2uiError) as caught:
        a2ui.compile_surface(source, surface_id=SID, catalog_id=a2ui.HERMES_V1_CATALOG_ID)
    assert caught.value.code == "unknown_component"
    assert caught.value.messages == ["Sequence is new in Hermes catalog 1.1, and the app showing this chat draws catalog "
                                     "1 only. Draw a Diagram or a Table of the steps in order instead."]
    fixture = load("render/invalid_sequence_for_v1_viewer.json")
    assert fixture["catalog_id"] == a2ui.HERMES_V1_CATALOG_ID and fixture["expect"]["reason"] == "unknown_component"


def test_a_v1_only_viewer_gets_a_diagram_with_its_frames_dropped():
    source = load("render/valid_diagram_frames_v1_1.json")["tool_args"]["a2ui"]
    v1 = a2ui.compile_surface(source, surface_id=SID, catalog_id=a2ui.HERMES_V1_CATALOG_ID)
    (component,) = v1.messages[0]["createSurface"]["components"]
    assert "frames" not in component and len(component["nodes"]) == 5
    assert "frames" not in compile_json(diagram(frames=[{"highlight": ["zz"], "note": "x"}]),
                                        catalog=a2ui.HERMES_V1_CATALOG_ID).messages[0]["createSurface"]["components"][0]
