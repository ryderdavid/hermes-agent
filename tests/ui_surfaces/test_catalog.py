"""The Hermes catalog file: a superset of the pinned SDK's A2UI v1.0 basic catalog without Video and
AudioPlayer, plus the Hermes components (design D11) and arithmetic, in the A2UI catalog file format. A change in the
pinned ``a2ui-agent-sdk`` that moves the basic catalog fails here, loudly."""

import json

import pytest

from tests.ui_surfaces.conftest import load
from ui_surfaces import a2ui, arithmetic

HERMES_COMPONENTS = {"Metric", "StatusRow", "Progress", "Badge", "Table", "BarList", "Sparkline", "Chart", "Diagram",
                     "Sequence", "OptionCompare", "DecisionCard", "CodeBlock", "FileRef", "Toggle"}
HERMES_FUNCTIONS = {"add", "subtract", "multiply", "divide", "round", "min", "max", "percent"}


@pytest.fixture(scope="module")
def catalog() -> dict:
    return json.loads(a2ui.HERMES_CATALOG_PATH.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def basic() -> dict:
    from a2ui.core.basic_catalog.v1_0 import BasicCatalog
    return BasicCatalog().to_json()


def test_it_is_an_a2ui_v1_catalog_file_with_the_hermes_id(catalog):
    assert catalog["catalogId"] == catalog["$id"] == a2ui.HERMES_CATALOG_ID
    assert catalog["protocolVersion"] == "1.0"
    assert isinstance(catalog["instructions"], str) and "## Hermes components" in catalog["instructions"]
    loaded = a2ui._catalog(a2ui.HERMES_CATALOG_ID)
    assert loaded.catalog_id == a2ui.HERMES_CATALOG_ID
    assert set(loaded.components) == set(catalog["components"])


def test_it_is_the_basic_catalog_minus_video_and_audio_plus_the_hermes_additions(catalog, basic):
    assert set(catalog["components"]) == (set(basic["components"]) - {"Video", "AudioPlayer"}) | HERMES_COMPONENTS
    assert set(catalog["functions"]) == set(basic["functions"]) | HERMES_FUNCTIONS
    for name in set(basic["components"]) - {"Video", "AudioPlayer"}:
        assert catalog["components"][name] == basic["components"][name], name
    for name in basic["functions"]:
        assert catalog["functions"][name] == basic["functions"][name], name
    assert catalog["$defs"]["Weight"] == basic["$defs"]["Weight"]


def test_the_unions_list_every_component_and_function(catalog):
    """Adding an entry means adding it to its union too: a renderer finds types through the union."""
    assert [ref["$ref"] for ref in catalog["$defs"]["anyComponent"]["oneOf"]] == [
        f"#/components/{name}" for name in catalog["components"]]
    assert [ref["$ref"] for ref in catalog["$defs"]["anyFunction"]["oneOf"]] == [
        f"#/functions/{name}" for name in catalog["functions"]]
    for name, spec in catalog["components"].items():
        body = spec["allOf"][-1] if "allOf" in spec else spec
        assert body["properties"]["component"] == {"const": name}
    for name in HERMES_FUNCTIONS:
        assert catalog["functions"][name]["returnType"] == "number"
        assert catalog["functions"][name]["properties"]["@call"] == {"const": name}


def test_express_positions_of_the_hermes_components_are_what_the_tool_description_teaches():
    """Express arguments are positional in catalog property order, and the model is taught that order."""
    from tools.ui_render_tool import UI_RENDER_SCHEMA
    description = UI_RENDER_SCHEMA["description"]
    for signature in ("Metric(label, value, delta?, trend?, caption?, provenance, unit, as_of)",
                      "StatusRow(label, status, detail?)",
                      "Progress(value?, max?, label?)"):
        assert signature in description
    compiled = a2ui.compile_surface(
        'm = Metric("Cost", "$5", "+1%", "up", "today", "measured", "USD", "2026-12-07")\n'
        's = StatusRow("Build", "ok", "fine")\n'
        'p = Progress(3, 10, "Step")\nroot = Column([m, s, p])', surface_id="s_aaaaaaaaaaaa")
    by_id = {c["id"]: c for c in compiled.messages[0]["createSurface"]["components"]}
    assert by_id["m"] == {"id": "m", "component": "Metric", "label": "Cost", "value": "$5", "delta": "+1%",
                          "trend": "up", "caption": "today", "provenance": "measured", "unit": "USD",
                          "as_of": "2026-12-07"}
    assert by_id["s"] == {"id": "s", "component": "StatusRow", "label": "Build", "status": "ok", "detail": "fine"}
    assert by_id["p"] == {"id": "p", "component": "Progress", "value": 3, "max": 10, "label": "Step"}


def test_every_function_the_tool_description_names_exists(catalog):
    from tools.ui_render_tool import UI_RENDER_SCHEMA
    description = UI_RENDER_SCHEMA["description"]
    assert HERMES_FUNCTIONS <= set(arithmetic.FUNCTIONS) and all(name in description for name in HERMES_FUNCTIONS)
    assert all(name in description for name in catalog["components"] if name not in {"Video", "AudioPlayer"})


def test_arithmetic_reference_matches_the_golden_cases():
    for case in load("functions/arithmetic_cases.json")["cases"]:
        assert arithmetic.evaluate(case["call"], case["args"]) == pytest.approx(case["result"], abs=1e-9), case
    assert arithmetic.evaluate("round", {"value": 2.5}) == 3.0
    assert arithmetic.evaluate("round", {"value": -2.5}) == -3.0
    assert arithmetic.evaluate("divide", {"a": 1, "b": 0}) == 0.0


def test_the_model_is_told_what_a_metric_takes_in_the_catalogs_own_words():
    """A model twice invented ``Metric`` properties for a state (OK, degraded). The tool description and
    the catalog instructions name the real ones and say where a state goes."""
    from pathlib import Path

    from tools.ui_render_tool import UI_RENDER_SCHEMA
    catalog = json.loads((Path(a2ui.__file__).parent / "catalogs" / "hermes_v1.json").read_text(encoding="utf-8"))
    metric = catalog["components"]["Metric"]
    assert metric["properties"]["trend"]["enum"] == ["up", "down", "flat"]
    assert metric["unevaluatedProperties"] is False
    named = {"label", "value", "delta", "trend", "caption", "provenance", "unit", "as_of"}
    assert named <= set(metric["properties"]) and set(metric["properties"]) - named <= {"component", "weight"}
    assert {"ok", "warning", "error"} <= set(catalog["components"]["StatusRow"]["properties"]["status"]["enum"])
    told = UI_RENDER_SCHEMA["description"]  # ui_ask takes ui_render's arguments and says so
    assert ("Metric(label, value, delta?, trend?, caption?, provenance, unit, as_of) with trend up|down|flat and "
            "no other property") in told
    assert "is a StatusRow or a Badge, never a Metric property" in told
    assert "`trend` is `up`, `down` or `flat` and nothing else" in catalog["instructions"]
    assert "belongs in a `StatusRow` or a `Badge`" in catalog["instructions"]


def test_an_invented_metric_property_or_trend_is_refused_with_the_rule():
    for source in ('root = Metric("API", "OK", status="degraded")', 'root = Metric("API", "99%", trend="degraded")'):
        with pytest.raises(a2ui.A2uiError):
            a2ui.compile_surface(source, surface_id="s_aaaaaaaaaaaa", catalog_id=a2ui.HERMES_CATALOG_ID, data=None,
                                 max_payload_bytes=262144)
    ok = a2ui.compile_surface('root = Row([Metric("p95", "230 ms", "-12 ms", "down", provenance="measured", unit="ms", '
                              'as_of="2026-12-07T14:02:00Z"), StatusRow("API", "warning", "degraded")])',
                              surface_id="s_aaaaaaaaaaaa", catalog_id=a2ui.HERMES_CATALOG_ID, data=None,
                              max_payload_bytes=262144)
    assert ok.payload["messages"]
