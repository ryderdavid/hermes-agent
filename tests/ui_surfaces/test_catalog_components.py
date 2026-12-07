"""The Hermes components of design D11 (Badge, Table, BarList, Sparkline, Chart, Diagram, OptionCompare,
DecisionCard, CodeBlock, FileRef, Toggle) and Sequence (catalog 1.1): closed and bounded schemas, the Express order the model is
taught, the examples in the catalog's own instructions, and the checks a schema cannot make."""

import json
import re

import pytest

from tests.ui_surfaces.conftest import FIXTURES, load
from tests.ui_surfaces.test_catalog import HERMES_COMPONENTS
from ui_surfaces import a2ui, catalog_checks

SID = "s_aaaaaaaaaaaa"
D11 = HERMES_COMPONENTS - {"Metric", "StatusRow", "Progress"}
CHOICE = {"event": {"name": "decide", "context": {"choice": "a"}}}
# Catalog 1.1 asks every Chart, Metric and Sparkline where its numbers come from; the checks here are others.
HONEST = {"provenance": "measured", "unit": "ms", "as_of": "2026-12-07T14:02:00Z"}
HONEST_EXPRESS = 'provenance="measured", unit="ms", as_of="2026-12-07T14:02:00Z"'


def _honest(component: dict) -> dict:
    return {**HONEST, **component} if component.get("component") in catalog_checks.QUANTITATIVE else component


@pytest.fixture(scope="module")
def catalog() -> dict:
    return json.loads(a2ui.HERMES_CATALOG_PATH.read_text(encoding="utf-8"))


def surface(*components: dict, data: dict | None = None, catalog: str = a2ui.HERMES_CATALOG_ID) -> a2ui.Compiled:
    return a2ui.compile_surface(json.dumps([{"version": "1.0", "createSurface": {
        "surfaceId": "x", "components": [_honest(c) for c in components]}}]), surface_id=SID, data=data,
        catalog_id=catalog)


def refused(*components: dict, data: dict | None = None, catalog: str = a2ui.HERMES_CATALOG_ID) -> a2ui.A2uiError:
    with pytest.raises(a2ui.A2uiError) as caught:
        surface(*components, data=data, catalog=catalog)
    return caught.value


def _walk(node, path=""):
    if isinstance(node, dict):
        yield path, node
        for key, value in node.items():
            yield from _walk(value, f"{path}/{key}")
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from _walk(value, f"{path}/{index}")


@pytest.mark.parametrize("name", sorted(HERMES_COMPONENTS))
def test_a_hermes_component_is_described_closed_and_bounded(catalog, name):
    """No free-form corner: unknown properties are refused at every level, every literal list has a
    maximum and every literal string a maximum length, an enum or a pattern."""
    spec = catalog["components"][name]
    assert len(spec["description"]) > 60 and spec["unevaluatedProperties"] is False
    assert spec["required"][0] == "component"
    for key, node in spec["properties"].items():
        assert key in ("component", "weight") or node["description"], key
    for path, node in _walk(spec["properties"]):
        if path.endswith("/properties") or "$ref" in node:
            continue
        if node.get("type") == "object" and "properties" in node:
            assert node["additionalProperties"] is False, path
        if node.get("type") == "array":
            assert isinstance(node.get("maxItems"), int), path
        if node.get("type") == "string" and "enum" not in node:
            assert "maxLength" in node or "pattern" in node, path


def test_the_instructions_say_when_to_draw_and_every_example_in_them_compiles(catalog):
    text = catalog["instructions"]
    for phrase in ("Text is the default", "at least one sentence of text", "Never invent data", "as of 14:02",
                   "## Actions", "## Arithmetic", "treat it as user input"):
        assert phrase in text, phrase
    examples = re.findall(r"```express\n(.*?)```", text, re.DOTALL)
    used = set()
    for example in examples:
        compiled = a2ui.compile_surface(example, surface_id=SID)
        used |= {c["component"] for c in compiled.messages[0]["createSurface"]["components"]}
    assert D11 <= used, D11 - used
    assert all(f"`{name}(" in text for name in HERMES_COMPONENTS)


def test_express_positions_are_the_ones_the_tool_description_teaches():
    from tools.ui_render_tool import A2UI_GUIDE
    for signature in ("Badge(label, tone?)", "Table(columns, rows, caption?)", "BarList(items, max?)",
                      "Sparkline(values, label?, latest?, provenance, unit, as_of)",
                      "Chart(kind, series, summary, xLabel?, yLabel?, provenance, unit, as_of)",
                      "Diagram(nodes, edges, summary, direction?, groups?, relayout?, frames?)",
                      "Sequence(actors, messages, summary, frames?)", "OptionCompare(options)",
                      "DecisionCard(question, choices, context?, recommendation?)",
                      "CodeBlock(code, language?, wrap?)", "FileRef(path, label?, kind?)",
                      "Toggle(label, value, detail?, icon?, action?)"):
        assert signature in A2UI_GUIDE, signature
    compiled = a2ui.compile_surface(
        'b = Badge("beta", "info")\nt = Table([{key: "k", label: "K"}], [{k: 1}], "cap")\n'
        'l = BarList([{label: "A", value: 1}], 5)\ns = Sparkline([1, 2], "lat", "2 ms", "measured", "ms", "now")\n'
        'c = Chart("bar", [{name: "A", points: [{x: "a", y: 1}]}], "One bar.", "X", "Y", "estimated", "USD", "now")\n'
        'd = Diagram([{id: "a", label: "A"}], [], "One node.", "right", [{id: "g", label: "G", members: ["a"]}], '
        'true, [{highlight: ["a"], note: "The only node."}])\n'
        'e = Sequence([{id: "x", label: "X"}, {id: "y", label: "Y"}], [{from: "x", to: "y", label: "hi", id: "m"}], '
        '"X greets Y.", [{highlight: ["m"], note: "The greeting."}])\n'
        'k = CodeBlock("x = 1", "python", true)\nf = FileRef("a/b.txt", "B", "file")\n'
        'g = Toggle("Dark", $/dark, "Use dark colours", "visibility", Event("set_dark", {on: $/dark}))\n'
        'q = DecisionCard("Go?", [{id: "a", label: "A", action: Event("decide", {choice: "a"})}, '
        '{id: "b", label: "B", action: Event("decide", {choice: "b"})}], "Context", "a")\n'
        'root = Column([b, t, l, s, c, d, e, k, f, g, q])', surface_id=SID)
    by_id = {c["id"]: c for c in compiled.messages[0]["createSurface"]["components"]}
    assert by_id["b"] == {"id": "b", "component": "Badge", "label": "beta", "tone": "info"}
    assert by_id["t"]["caption"] == "cap" and by_id["l"]["max"] == 5
    assert (by_id["s"]["label"], by_id["s"]["latest"], by_id["s"]["unit"]) == ("lat", "2 ms", "ms")
    assert (by_id["c"]["summary"], by_id["c"]["xLabel"], by_id["c"]["yLabel"]) == ("One bar.", "X", "Y")
    assert (by_id["c"]["provenance"], by_id["c"]["unit"], by_id["c"]["as_of"]) == ("estimated", "USD", "now")
    assert (by_id["d"]["summary"], by_id["d"]["direction"], by_id["d"]["relayout"]) == ("One node.", "right", True)
    assert by_id["d"]["frames"] == [{"highlight": ["a"], "note": "The only node."}]
    assert by_id["e"] == {"id": "e", "component": "Sequence", "actors": [{"id": "x", "label": "X"}, {"id": "y", "label": "Y"}],
                          "messages": [{"from": "x", "to": "y", "label": "hi", "id": "m"}], "summary": "X greets Y.",
                          "frames": [{"highlight": ["m"], "note": "The greeting."}]}
    assert by_id["k"] == {"id": "k", "component": "CodeBlock", "code": "x = 1", "language": "python", "wrap": True}
    assert by_id["f"] == {"id": "f", "component": "FileRef", "path": "a/b.txt", "label": "B", "kind": "file"}
    assert by_id["g"] == {"id": "g", "component": "Toggle", "label": "Dark", "value": {"@path": "/dark"},
                          "detail": "Use dark colours", "icon": "visibility",
                          "action": {"event": {"name": "set_dark", "context": {"on": {"@path": "/dark"}}}}}
    assert (by_id["q"]["context"], by_id["q"]["recommendation"]) == ("Context", "a")
    assert compiled.actions == ("set_dark", "decide")


def test_every_enum_value_in_the_catalog_is_taught_by_the_tool_description(catalog):
    """A value list the guide leaves out is one a model guesses (Diagram shape "circle", TextField variant
    "multiline"; hermes-agent-dc5.29). Each enum is taught as one a|b|c list with exactly its values, or every
    value quoted (the provenance sentence)."""
    from tools.ui_render_tool import A2UI_GUIDE
    lists = [set(found.split("|")) for found in re.findall(r"\w+(?:\|\w+)+", A2UI_GUIDE)]
    quoted = set(re.findall(r'"(\w+)"', A2UI_GUIDE))
    enums = [(path, set(node["enum"])) for path, node in _walk(catalog["components"]) if "enum" in node]
    assert len(enums) > 30  # the walk reaches nested items and allOf branches
    untaught = {path: sorted(values) for path, values in enums if values not in lists and not values <= quoted}
    assert not untaught, untaught


def test_the_guide_says_a_check_needs_a_condition_and_its_example_compiles():
    from tools.ui_render_tool import A2UI_GUIDE
    example = re.search(r"checks=\[\{condition: .*?\}\]", A2UI_GUIDE).group(0)
    assert "every check needs both condition and message" in A2UI_GUIDE
    compiled = a2ui.compile_surface(f'$/a = ""\nroot = TextField("Title", $/a, variant="longText", {example})',
                                    surface_id=SID)
    field = compiled.messages[0]["createSurface"]["components"][0]
    assert field["checks"] == [{"condition": {"@call": "required", "args": {"value": {"@path": "/a"}}},
                                "message": "Required"}]


def test_actions_inside_options_and_choices_are_surface_actions():
    """An action is an ordinary A2UI event action on each item, so its name is in the envelope's
    ``actions`` and ``ui.surface.action`` accepts it."""
    for name in ("valid_option_compare", "valid_decision_card", "valid_toggle"):
        fixture = load(f"render/{name}.json")
        assert fixture["envelope"]["actions"] == fixture["expect"]["actions"] != []
    options = load("render/valid_option_compare.json")["envelope"]["payload"]["messages"][0]["createSurface"]
    assert [option["action"]["event"]["context"] for option in options["components"][0]["options"]] == [
        {"option": "managed"}, {"option": "self"}]
    assert refused({"id": "root", "component": "DecisionCard", "question": "Q?", "choices": [
        {"id": "a", "label": "A"}, {"id": "b", "label": "B", "action": CHOICE}]}).code == "invalid_payload"


def test_dynamic_values_lists_from_the_data_model_and_numbers_from_functions():
    bound = load("render/valid_table_bound.json")["envelope"]["payload"]["messages"][0]["createSurface"]
    assert bound["components"][0]["rows"] == {"@path": "/rows"} and len(bound["dataModel"]["rows"]) == 2
    slider = load("render/valid_chart_follows_slider.json")["envelope"]["payload"]["messages"][0]["createSurface"]
    chart = next(c for c in slider["components"] if c["component"] == "Chart")
    assert chart["series"][0]["points"][1]["y"]["@call"] == "add"
    for source in ('root = BarList($/bars)', f'root = Sparkline($/values, {HONEST_EXPRESS})',
                   f'root = Chart("line", $/series, "s", {HONEST_EXPRESS})',
                   f'root = Chart("line", [{{name: "A", points: $/points}}], "s", {HONEST_EXPRESS})',
                   'root = BarList([{label: "A", value: percent($/a, $/b)}])'):
        a2ui.compile_surface(source, surface_id=SID)


OVER_LIMIT = [
    {"component": "Table", "columns": [{"key": f"k{i}", "label": "K"} for i in range(9)], "rows": []},
    {"component": "Table", "columns": [{"key": "k", "label": "K"}], "rows": [{"k": 1}] * 201},
    {"component": "BarList", "items": [{"label": "A", "value": 1}] * 31},
    {"component": "Sparkline", "values": [1] * 501},
    {"component": "Chart", "kind": "bar", "summary": "s", "series": [{"name": "A", "points": []}] * 7},
    {"component": "Chart", "kind": "line", "summary": "s",
     "series": [{"name": "A", "points": [{"x": 1, "y": 1}] * 501}]},
    {"component": "Chart", "kind": "pie", "summary": "s", "series": [{"name": "A", "points": []}] * 2},
    {"component": "Chart", "kind": "pie", "summary": "s",
     "series": [{"name": "A", "points": [{"x": "a", "y": 1}] * 13}]},
    {"component": "Diagram", "summary": "s", "edges": [],  # catalog 1.1 takes 200 nodes and 400 edges (C3-D8)
     "nodes": [{"id": f"n{i}", "label": "N"} for i in range(201)]},
    {"component": "Diagram", "summary": "s", "nodes": [{"id": "a", "label": "A"}],
     "edges": [{"from": "a", "to": "a"}] * 401},
    {"component": "Diagram", "summary": "s", "nodes": [{"id": "a", "label": "A"}], "edges": [],
     "groups": [{"id": f"g{i}", "label": "G", "members": ["a"]} for i in range(11)]},
    {"component": "OptionCompare", "options": [{"id": "a", "title": "A", "points": []}]},
    {"component": "OptionCompare", "options": [{"id": f"o{i}", "title": "A", "points": []} for i in range(5)]},
    {"component": "OptionCompare", "options": [
        {"id": "a", "title": "A", "points": [{"label": "L", "value": "v"}] * 9}, {"id": "b", "title": "B", "points": []}]},
    {"component": "DecisionCard", "question": "Q?", "choices": [{"id": "a", "label": "A", "action": CHOICE}]},
    {"component": "DecisionCard", "question": "Q?",
     "choices": [{"id": f"c{i}", "label": "C", "action": CHOICE} for i in range(6)]},
    {"component": "CodeBlock", "code": "x" * 20001},
    {"component": "FileRef", "path": "p" * 1025},
    {"component": "Badge", "label": "x", "colour": "#ff0000"},
    {"component": "Diagram", "summary": "s", "edges": [], "nodes": [{"id": "a", "label": "A", "x": 10, "y": 20}]},
    {"component": "Chart", "kind": "line", "series": [{"name": "A", "points": []}]},
    {"component": "Diagram", "nodes": [{"id": "a", "label": "A"}], "edges": []},
]


@pytest.mark.parametrize("component", OVER_LIMIT, ids=lambda c: f"{c['component']}-{len(json.dumps(c))}")
def test_over_a_limit_outside_the_schema_or_without_a_required_summary_is_refused(component):
    error = refused({"id": "root", **component})
    assert error.code == "invalid_payload" and all(len(message) <= 400 for message in error.messages)


@pytest.mark.parametrize("component", [
    {"component": "Badge", "label": "x", "tone": "purple"},
    {"component": "Table", "columns": [{"key": "k", "label": "K", "align": "middle"}], "rows": []},
    {"component": "Table", "columns": [{"key": "k", "label": "K", "format": "currency"}], "rows": []},
    {"component": "Chart", "kind": "radar", "summary": "s", "series": [{"name": "A", "points": []}]},
    {"component": "Diagram", "summary": "s", "edges": [], "direction": "up", "nodes": [{"id": "a", "label": "A"}]},
    {"component": "Diagram", "summary": "s", "edges": [], "nodes": [{"id": "a", "label": "A", "shape": "star"}]},
    {"component": "Diagram", "summary": "s", "edges": [], "nodes": [{"id": "a", "label": "A", "tone": "red"}]},
    {"component": "FileRef", "path": "a.mp4", "kind": "video"},
    {"component": "Toggle", "label": "x", "value": True, "icon": "rocket"},
    {"component": "DecisionCard", "question": "Q?", "choices": [
        {"id": "a", "label": "A", "tone": "danger", "action": CHOICE}, {"id": "b", "label": "B", "action": CHOICE}]},
], ids=lambda c: f"{c['component']}-{len(json.dumps(c))}")
def test_a_value_outside_an_enum_is_refused(component):
    assert refused({"id": "root", **component}).code == "invalid_payload"


def test_the_invalid_fixtures_cover_an_over_limit_and_a_wrong_enum_case_for_clients():
    for name, component in (("invalid_over_limit", "Diagram"), ("invalid_wrong_enum", "Badge"),
                            ("invalid_dangling_reference", "Diagram")):
        fixture = load(f"render/{name}.json")
        case = fixture["client_case"]["envelope"]["payload"]["messages"][0]["createSurface"]["components"]
        assert fixture["expect"]["stored"] is False and fixture["client_case"]["expect"] == "fallback"
        assert case[0]["component"] == component
        assert refused(*case, catalog=fixture["catalog_id"]).code == "invalid_payload"
    assert {path.name for path in (FIXTURES / "render").glob("valid_*.json")} >= {
        f"valid_{stem}.json" for stem in ("badge", "table", "bar_list", "sparkline", "chart_line", "chart_pie",
                                          "diagram", "option_compare", "decision_card", "code_block", "file_ref",
                                          "toggle")}


def test_ids_must_be_unique_and_references_must_exist():
    node = {"id": "a", "label": "A"}
    messages = refused({"id": "root", "component": "Diagram", "summary": "s", "nodes": [node, node],
                        "edges": [{"from": "a", "to": "zz"}],
                        "groups": [{"id": "g", "label": "G", "members": ["a", "q"]}]}).messages
    assert "repeated: a" in messages[0] and "do not exist: q, zz" in messages[1]
    two_groups = [{"id": "g1", "label": "G", "members": ["a"]}, {"id": "g2", "label": "G", "members": ["a"]}]
    assert "at most one group" in refused({"id": "root", "component": "Diagram", "summary": "s", "nodes": [node],
                                           "edges": [], "groups": two_groups}).messages[0]
    choices = [{"id": "a", "label": "A", "action": CHOICE}, {"id": "a", "label": "B", "action": CHOICE}]
    messages = refused({"id": "root", "component": "DecisionCard", "question": "Q?", "choices": choices,
                        "recommendation": "c"}).messages
    assert "repeated: a" in messages[0] and "'c' is not the id of a choice" in messages[1]
    options = [{"id": "a", "title": "A", "points": [], "recommended": True},
               {"id": "a", "title": "B", "points": [], "recommended": True}]
    assert len(refused({"id": "root", "component": "OptionCompare", "options": options}).messages) == 2
    assert "column keys" in refused({"id": "root", "component": "Table", "rows": [], "columns": [
        {"key": "k", "label": "K"}, {"key": "k", "label": "K2"}]}).messages[0]


def test_a_list_read_from_the_first_data_model_is_held_to_the_same_limit():
    table = {"id": "root", "component": "Table", "columns": [{"key": "k", "label": "K"}], "rows": {"@path": "/rows"}}
    surface(table, data={"rows": [{"k": 1}] * 200})
    assert "draws at most 200" in refused(table, data={"rows": [{"k": 1}] * 201}).messages[0]
    pie = {"id": "root", "component": "Chart", "kind": "pie", "summary": "s",
           "series": [{"name": "A", "points": {"@path": "/slices"}}]}
    assert "the most is 12" in refused(pie, data={"slices": [{"x": "a", "y": 1}] * 13}).messages[0]
    assert "at most 6" in refused({"id": "root", "component": "Chart", "kind": "line", "summary": "s",
                                   "series": {"@path": "/s"}}, data={"s": [{"name": "A", "points": []}] * 7}).messages[0]
    # A path that leads nowhere yet, or a relative one inside a template, is not a problem.
    assert catalog_checks.problems([{**table, "rows": {"@path": "/later"}}, {**table, "rows": {"@path": "rows"}}], {}) == []
