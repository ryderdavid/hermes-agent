"""The golden fixtures in ``tests/fixtures/ui_surfaces`` are current, match their manifest, and say what
the wire contract says. A client repository keeps a byte-identical copy and checks the same manifest."""

import hashlib
import importlib.util
import json
from pathlib import Path

import pytest

from tests.ui_surfaces.conftest import FIXTURES, load
from tui_gateway.contracts import ui_surfaces as wire
from tui_gateway.contracts.registry import EVENTS, METHODS, check_payload, check_result
from ui_surfaces import a2ui

REPO = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def generator():
    spec = importlib.util.spec_from_file_location("gen_ui_surface_fixtures", REPO / "scripts" / "gen_ui_surface_fixtures.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_manifest_matches_every_file():
    manifest = load("manifest.json")
    on_disk = {path.relative_to(FIXTURES).as_posix() for path in FIXTURES.rglob("*.json")} - {"manifest.json"}

    assert set(manifest["files"]) == on_disk
    for name, digest in manifest["files"].items():
        assert hashlib.sha256((FIXTURES / name).read_bytes()).hexdigest() == digest, name
    assert manifest["catalog_id"] == a2ui.HERMES_CATALOG_ID


def test_the_committed_fixtures_are_what_the_code_renders(generator):
    stale = [path.relative_to(REPO).as_posix() for path, text in generator.render_all().items()
             if (path.read_text(encoding="utf-8") if path.exists() else None) != text]
    assert not stale, f"stale fixtures {stale}: run scripts/gen_ui_surface_fixtures.py"


def test_the_catalog_copy_is_the_source_of_truth_byte_for_byte():
    assert (FIXTURES / "catalog" / "hermes_v1.json").read_bytes() == a2ui.HERMES_CATALOG_PATH.read_bytes()


def test_the_required_cases_are_all_there():
    names = {path.relative_to(FIXTURES).as_posix() for path in FIXTURES.rglob("*.json")}
    assert names >= {
        "render/valid_metric_card.json", "render/valid_calculator.json", "render/valid_follow_up_card.json",
        "render/invalid_unknown_component.json", "render/invalid_oversized.json",
        "render/invalid_missing_fallback.json", "render/invalid_malformed_a2ui.json",
        "events/in_order.json", "events/duplicate.json", "events/gap.json", "events/out_of_order.json",
        "reads/get_persisted.json"}
    for path in FIXTURES.rglob("*.json"):
        if path.name not in {"manifest.json", "hermes_v1.json"} and "canvas_page" not in path.parts:
            assert json.loads(path.read_text(encoding="utf-8"))["_comment"], path.name


def test_the_calculator_uses_every_arithmetic_function_on_two_way_bound_fields():
    fixture = load("render/valid_calculator.json")
    surface = fixture["envelope"]["payload"]["messages"][0]["createSurface"]
    text = json.dumps(surface)
    for function in ("add", "subtract", "multiply", "divide", "round", "min", "max", "percent"):
        assert f'"@call": "{function}"' in text, function
    fields = [c for c in surface["components"] if c["component"] == "TextField"]
    assert [c["value"] for c in fields] == [{"@path": "/a"}, {"@path": "/b"}]
    assert surface["dataModel"] == {"a": 12, "b": 30} and fixture["envelope"]["actions"] == []
    assert fixture["local_evaluation"][0]["values"]["add"] == 42


@pytest.mark.parametrize("path", sorted(p.relative_to(FIXTURES).as_posix() for p in FIXTURES.rglob("*.json")))
def test_every_envelope_event_and_response_validates_against_the_wire_contract(path):
    fixture = load(path)
    if "envelope" in fixture:
        wire.SurfaceEnvelope.model_validate(fixture["envelope"])
    for frame in fixture.get("events", ()):
        params = frame["params"]
        assert params["type"] in EVENTS and params["session_id"] == fixture["session_id"]
        check_payload(params["type"], params["payload"])
    if "get_result" in fixture:
        check_result(METHODS["ui.surface.get"], fixture["get_result"])
    if "request" in fixture and fixture["request"]["method"] in METHODS:
        contract = METHODS[fixture["request"]["method"]]
        contract.params.model_validate(fixture["request"]["params"])
        if "result" in fixture.get("response", {}):
            check_result(contract, fixture["response"]["result"])


@pytest.mark.parametrize("name", ["in_order", "duplicate", "gap", "out_of_order", "removed"])
def test_event_sequences_end_where_the_client_rule_says(name):
    """A reference client that follows docs/ui-surfaces.md §3 literally ends in each fixture's state."""
    fixture = load(f"events/{name}.json")
    held, applied, reads = None, [], 0

    def repair():
        nonlocal held, reads
        held, reads = fixture["get_result"]["surface"], reads + 1

    for frame in fixture["events"]:
        kind, payload = frame["params"]["type"].rsplit(".", 1)[1], frame["params"]["payload"]
        if kind == "snapshot":
            ok = held is None or payload["surface"]["revision"] > held["revision"]
            if ok:
                held = json.loads(json.dumps(payload["surface"]))
        elif kind == "patch":
            ok = held is not None and payload["base_revision"] == held["revision"]
            if ok:
                for message in payload["messages"]:
                    update = message["updateDataModel"]
                    held["payload"]["messages"][0]["createSurface"]["dataModel"][update["path"].lstrip("/")] = update["value"]
                held.update(revision=payload["revision"], **{k: payload[k] for k in ("status", "actions") if k in payload})
        else:
            ok = held is not None and payload["revision"] - 1 == held["revision"]
            if ok:
                held.update(revision=payload["revision"], status=payload.get("status", "removed"))
        applied.append(ok)
        if not ok and kind != "snapshot" and payload["revision"] > held["revision"]:
            repair()

    expect = fixture["expect"]
    assert applied == expect["applied"]
    assert (held["revision"], held["status"]) == (expect["revision"], expect["status"])
    if "data_model" in expect:
        assert held["payload"]["messages"][0]["createSurface"]["dataModel"] == expect["data_model"]
    assert reads == expect.get("repair_reads", reads)
    assert reads <= expect.get("repair_reads_at_most", reads) and reads >= expect.get("repair_reads_at_least", 0)
