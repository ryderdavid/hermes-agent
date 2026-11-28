"""The canvas fixtures in ``tests/fixtures/ui_surfaces/canvas`` say what the code does: every one is
replayed against the document model, the operation path and the wire contract. The canvas page's own
fixtures, when a copy is present under ``canvas_page/``, are held to the same contract."""

import base64
import copy
import json

import pytest

from tests.ui_surfaces.conftest import FIXTURES, load
from tui_gateway.contracts.registry import METHODS, check_payload, check_result
from ui_surfaces import canvas, canvas_facts, canvas_images, canvas_service, limits
from ui_surfaces.store import SurfaceStore

PAGE = FIXTURES / "canvas_page"


def test_the_required_canvas_fixtures_are_there():
    names = {path.relative_to(FIXTURES).as_posix() for path in (FIXTURES / "canvas").glob("*.json")}
    assert names == {f"canvas/{name}.json" for name in (
        "document_all_kinds", "ops_sequence", "conflict", "refusals", "limits", "images", "facts", "engine_data",
        "actions", "selection", "create")}
    assert set(names) <= set(load("manifest.json")["files"])


def test_the_sample_document_has_every_kind_an_unknown_one_and_is_valid():
    fixture = load("canvas/document_all_kinds.json")
    envelope, document = fixture["envelope"], fixture["envelope"]["payload"]["document"]

    assert canvas.check_document(document) is document
    kinds = {element["kind"] for element in document["elements"]}
    assert set(canvas.KNOWN_KINDS) < kinds and kinds - set(canvas.KNOWN_KINDS) == set(fixture["expect"]["unknown_kinds"])
    assert {e["ref"]["kind"] for e in document["elements"] if e["kind"] == "card"} == set(canvas_facts.REF_KINDS)
    assert {e.get("shape") for e in document["elements"] if e["kind"] == "node"} == set(canvas.SHAPES)
    assert document["engine_data"]["engine"] and (envelope["renderer"], envelope["renderer_version"]) == ("canvas", "1")
    assert "catalog_id" not in envelope and set(envelope["payload"]) == {"document", "facts"}
    assert set(envelope["payload"]["facts"]) == set(canvas_facts.card_refs(document))
    assert fixture["expect"]["document_bytes"] == canvas.document_bytes(document) <= limits.CANVAS_MAX_DOCUMENT_BYTES
    assert fixture["expect"]["summary"] == canvas.summary(envelope["title"], document)


def test_the_sample_document_survives_load_edit_save_through_the_store(db):
    document = load("canvas/document_all_kinds.json")["envelope"]["payload"]["document"]
    surface = SurfaceStore(db).save("chat", "s_c4a11e5d7b20", name="release_plan", renderer="canvas",
                                    renderer_version="1", catalog_id=None, title="Release plan", fallback_text="x",
                                    actions=(), payload={"document": document})

    canvas_service.apply(db, "chat", [{"op": "update", "id": "api", "patch": {"x": 41}},
                                      {"op": "create", "element": {"id": "tmp", "kind": "note", "x": 0, "y": 0, "w": 1, "h": 1}},
                                      {"op": "delete", "id": "tmp"}], surface_id=surface.surface_id, base_revision=1)
    after = SurfaceStore(db).get("chat", surface.surface_id).payload["document"]

    was = {e["id"]: e for e in document["elements"]}
    for element in after["elements"]:
        if element["id"] != "api":
            assert canvas.dumps(element) == canvas.dumps(was[element["id"]]), element["id"]
    assert canvas.dumps(after["engine_data"]) == canvas.dumps(document["engine_data"])
    assert [e["id"] for e in after["elements"]] == [e["id"] for e in document["elements"]]


def test_the_ops_sequence_replays_to_each_document_and_event(db):
    fixture = load("canvas/ops_sequence.json")
    surface = SurfaceStore(db).save("chat", fixture["surface_id"], name="release_plan", renderer="canvas",
                                    renderer_version="1", catalog_id=None, title="Release plan",
                                    fallback_text=fixture["start"]["fallback_text"],
                                    actions=(), payload={"document": fixture["start"]["document"]})
    assert {step["origin"] for step in fixture["steps"]} == {"app", "agent"}

    for step in fixture["steps"]:
        edit = canvas_service.apply(db, "chat", copy.deepcopy(step["ops"]), surface_id=surface.surface_id,
                                    base_revision=step["base_revision"], title=step.get("tool_args", {}).get("title"))
        patches = [e["params"]["payload"] for e in step["events"] if e["params"]["type"] == "ui.surface.patch"]
        hints = [e["params"]["payload"] for e in step["events"] if e["params"]["type"] == "ui.canvas.hint"]
        assert edit.surface.payload["document"] == step["document_after"]
        assert edit.revision == step["revision_after"]
        assert [p["ops"] for p in patches] == ([edit.ops] if edit.ops else [])
        assert [{k: v for k, v in h.items() if k != "surface_id"} for h in hints] == ([edit.hints] if edit.hints else [])
        if edit.ops:
            assert (patches[0]["base_revision"], patches[0]["revision"]) == (step["base_revision"], step["revision_after"])
            assert edit.surface.fallback_text == step["fallback_text_after"]
            # What a patch carries beyond the operations: the time, and the texts the edit changed.
            assert patches[0]["updated_at"].endswith("Z")
            assert patches[0].get("fallback_text") == (edit.surface.fallback_text if edit.refallback else None)
            assert patches[0].get("title") == (edit.surface.title if edit.retitled else None)
        if "request" in step:
            METHODS["ui.canvas.apply"].params.model_validate(step["request"]["params"])
            check_result(METHODS["ui.canvas.apply"], step["response"]["result"])
        for event in step["events"]:
            check_payload(event["params"]["type"], event["params"]["payload"])
    assert fixture["end"] == {"revision": edit.revision, "document": edit.surface.payload["document"],
                              "title": edit.surface.title}
    assert fixture["events"] == [event for step in fixture["steps"] for event in step["events"]]
    carried = [sorted(set(e["params"]["payload"]) & {"fallback_text", "title"}) for e in fixture["events"]
               if e["params"]["type"] == "ui.surface.patch"]
    assert [] in carried and ["fallback_text"] in carried and ["fallback_text", "title"] in carried
    ids = [e["id"] for e in fixture["end"]["document"]["elements"]]
    assert ids == ["plan", "ship"] and "parent" not in fixture["end"]["document"]["elements"][1]  # cascade, parent cleared


def test_the_engine_data_fixture_replays_through_the_store(db):
    fixture = load("canvas/engine_data.json")
    store = SurfaceStore(db)
    surface = store.save("chat", fixture["surface_id"], name="plan", renderer="canvas", renderer_version="1",
                         catalog_id=None, title="Plan", fallback_text=fixture["start"]["fallback_text"], actions=(),
                         payload={"document": fixture["start"]["document"]})

    for step in fixture["steps"]:
        params = step["request"]["params"]
        edit = canvas_service.apply(db, "chat", params["ops"], surface_id=surface.surface_id,
                                    base_revision=params["base_revision"], request_id=params["request_id"])
        patch = step["event"]["params"]["payload"]
        assert {"revision": edit.revision} == step["response"]["result"]
        assert (edit.base_revision, edit.surface.revision, edit.ops) == (
            patch["base_revision"], patch["revision"], patch["ops"])
        assert "updated_at" in patch and ("fallback_text" in patch) == edit.refallback  # layout hints change no summary
        stored = store.get("chat", surface.surface_id).payload["document"]
        assert canvas.dumps(stored) == canvas.dumps(step["document_after"])
        check_payload("ui.surface.patch", patch)
    assert canvas.dumps(stored) == canvas.dumps(fixture["expect"]["document"]) and "engine_data" not in stored
    params = fixture["refused"]["request"]["params"]
    with pytest.raises(canvas.CanvasRefused) as info:
        canvas_service.apply(db, "chat", params["ops"], surface_id=surface.surface_id,
                             base_revision=params["base_revision"])
    assert info.value.data == fixture["refused"]["response"]["error"]["data"]


def test_the_conflict_case_is_refused_exactly_so_and_the_owners_edit_stands(db):
    from tools.canvas_edit_tool import _refusal
    fixture = load("canvas/conflict.json")
    surface = SurfaceStore(db).save("chat", fixture["surface_id"], name="release_plan", renderer="canvas",
                                    renderer_version="1", catalog_id=None, title="Release plan", fallback_text="x",
                                    actions=(), payload={"document": fixture["base"]["document"]})
    owner = fixture["owner_edit"]["request"]["params"]
    assert canvas_service.apply(db, "chat", owner["ops"], surface_id=surface.surface_id,
                                base_revision=owner["base_revision"]).revision == 2

    with pytest.raises(canvas.CanvasRefused) as info:
        canvas_service.apply(db, "chat", json.loads(fixture["agent_call"]["tool_args"]["ops"]), name="release_plan",
                             base_revision=fixture["agent_call"]["tool_args"]["base_revision"])

    error = fixture["response"]["error"]
    assert (info.value.code, info.value.message, info.value.data) == (error["code"], error["message"], error["data"])
    stored = SurfaceStore(db).get("chat", surface.surface_id)
    assert (stored.revision, stored.payload["document"]) == (fixture["expect"]["revision"], fixture["expect"]["document"])
    assert json.loads(_refusal(info.value, lambda: stored.payload["document"]["elements"])) == fixture["agent_call"]["tool_result"]
    said = fixture["agent_call"]["tool_result"]["error"]
    assert all(element_id in said for element_id in error["data"]["changed"]) and "base_revision 2" in said
    retry = fixture["retry"]
    again = canvas_service.apply(db, "chat", json.loads(retry["tool_args"]["ops"]), name="release_plan",
                                 base_revision=retry["tool_args"]["base_revision"])
    assert (again.revision, again.surface.payload["document"]) == (retry["revision_after"], retry["document_after"])


def test_every_refusal_fixture_is_what_the_code_answers():
    fixture = load("canvas/refusals.json")
    assert {case["reason"] for case in fixture["cases"]} | {"stale_revision"} == set(canvas.REFUSAL_CODES) - {"unknown_image"}

    for case in fixture["cases"]:
        error = case["response"]["error"]
        METHODS["ui.canvas.apply"].params.model_validate(case["request"]["params"])
        assert error["data"]["reason"] == case["reason"] and error["code"] == canvas.REFUSAL_CODES[case["reason"]]
        if case["reason"] == "unknown_surface":
            continue
        before = copy.deepcopy(fixture["document"])
        with pytest.raises(canvas.CanvasRefused) as info:
            canvas.apply_ops(fixture["document"], case["request"]["params"]["ops"])
        assert (info.value.code, info.value.message, info.value.data) == (error["code"], error["message"], error["data"])
        assert fixture["document"] == before


def test_the_limits_fixture_is_the_code():
    fixture = load("canvas/limits.json")
    assert fixture["limits"] == limits.CANVAS_LIMITS
    assert fixture["refusals"] == {name: {"reason": "limit_exceeded", "limit": name, "max": value}
                                   for name, value in limits.CANVAS_LIMITS.items()}


def test_the_image_fixture_round_trips_through_the_store(tmp_path):
    fixture = load("canvas/images.json")
    store = canvas_images.ImageStore(canvas_images.image_directory(tmp_path, "chat", fixture["surface_id"]))
    data = base64.b64decode(fixture["put"]["request"]["params"]["data_base64"])

    image_id, kind, _fresh = store.put(data)

    assert fixture["put"]["response"]["result"] == {"image_id": image_id, "content_type": kind, "bytes": len(data)}
    assert fixture["get"]["response"]["result"]["data_base64"] == base64.b64encode(store.get(image_id)[0]).decode()
    for name in ("put", "get"):
        METHODS[f"ui.canvas.image.{name}"].params.model_validate(fixture[name]["request"]["params"])
        check_result(METHODS[f"ui.canvas.image.{name}"], fixture[name]["response"]["result"])
    assert fixture["place"]["element"]["image_id"] == image_id
    canvas.apply_ops(canvas.empty_document(), [fixture["place"]])
    with pytest.raises(canvas.CanvasRefused) as info:
        store.put(base64.b64decode(fixture["refused"][0]["data_base64"]))
    assert info.value.data == fixture["refused"][0]["error"]["data"]
    assert [case["error"]["data"]["reason"] for case in fixture["refused"]] == [
        "limit_exceeded", "limit_exceeded", "limit_exceeded", "unknown_image", "unknown_surface"]


def test_the_facts_fixture_has_the_shape_the_resolver_produces():
    fixture = load("canvas/facts.json")
    facts = fixture["get_result"]["surface"]["payload"]["facts"]

    assert fixture["status_values"] == list(canvas_facts.STATUSES)
    assert set(fixture["status_by_ref_kind"]) == set(canvas_facts.REF_KINDS)
    for fact in facts.values():
        assert fact["status"] in canvas_facts.STATUSES and isinstance(fact["stale"], bool)
        assert set(fact) <= {"title", "status", "detail", "progress", "read_at", "stale"}
        assert fact["stale"] or "read_at" in fact
    assert facts["gone_a"] == {"stale": True, "status": "unknown"} and facts["file_a"]["stale"] is True
    check_result(METHODS["ui.canvas.watch"], fixture["watch"]["response"]["result"])
    (event,) = fixture["events"]
    held = {**facts, **event["params"]["payload"]["facts"]}  # a partial event is merged over what is held
    assert held == fixture["expect"]["facts"]
    assert canvas_facts.changed(facts, held) == event["params"]["payload"]["facts"]
    assert "facts" not in json.dumps(fixture["get_result"]["surface"]["payload"]["document"])


# ── the canvas page's own fixtures, when a copy is present ──────────────────
def _documents(value, found):
    """Every canvas document inside a fixture, wherever its author put it."""
    if isinstance(value, dict):
        if value.get("schema") == 1 and isinstance(value.get("elements"), list):
            found.append(value)
        for child in value.values():
            _documents(child, found)
    elif isinstance(value, list):
        for child in value:
            _documents(child, found)
    return found


@pytest.mark.parametrize("path", sorted(PAGE.rglob("*.json")), ids=lambda p: p.relative_to(PAGE).as_posix())
def test_every_document_in_the_canvas_pages_fixtures_is_valid_here(path):
    for document in _documents(json.loads(path.read_text(encoding="utf-8")), []):
        canvas.check_document(document)


def page(name: str):
    return json.loads((PAGE / name).read_text(encoding="utf-8"))


def test_the_pages_sample_document_has_what_its_readme_says_and_is_kept_whole(db):
    document = page("sample-document.json")
    kinds = {element["kind"] for element in document["elements"]}

    assert set(canvas.KNOWN_KINDS) < kinds and "stroke" in kinds and document["engine_data"]["engine"]
    surface = SurfaceStore(db).save("chat", "s_c4a11e5d7b20", name="page", renderer="canvas", renderer_version="1",
                                    catalog_id=None, title="Page", fallback_text="x", actions=(),
                                    payload={"document": document})
    canvas_service.apply(db, "chat", [{"op": "update", "id": "n_start", "patch": {"x": 33}}],
                         surface_id=surface.surface_id, base_revision=1)
    after = SurfaceStore(db).get("chat", surface.surface_id).payload["document"]
    was = {e["id"]: e for e in document["elements"]}
    assert all(canvas.dumps(e) == canvas.dumps(was[e["id"]]) for e in after["elements"] if e["id"] != "n_start")
    assert canvas.dumps(after["engine_data"]) == canvas.dumps(document["engine_data"])
    kept = {e["id"]: e for e in after["elements"]}
    assert kept["n_fix"]["x_reviewed_by"] == "someone" and kept["e_check_fix"]["x_style"] == "dashed"
    assert kept["s_scribble"]["points"] == [[0, 0], [40, 30], [120, 80]]


def test_the_pages_ops_sequence_gives_the_results_it_expects_here():
    fixture, document = page("ops-sequence.json"), page("sample-document.json")
    revision = fixture["base_revision"]

    for batch in fixture["batches"]:
        applied = canvas.apply_ops(document, batch["ops"])
        document, revision, expect = applied.document, revision + 1, batch["expect"]
        by_id = {e["id"]: e for e in document["elements"]}
        assert (revision, len(document["elements"])) == (expect["revision"], expect["element_count"])
        assert all(key in by_id for key in expect.get("has", ())) and not any(key in by_id for key in expect.get("gone", ()))
        assert all("parent" not in by_id[key] for key in expect.get("parent_cleared", ()))
        if "n_ship" in expect:
            want, got = expect["n_ship"], by_id["n_ship"]
            assert (got["label"], got["x"], "tone" in got, got["data"]) == (
                want["label"], want["x"], want["has_tone"], want["data"])
    for case in fixture["refused"]:
        before = copy.deepcopy(document)
        with pytest.raises(canvas.CanvasRefused) as info:
            canvas.apply_ops(document, case["ops"])
        assert info.value.reason == case["reason"] and document == before  # atomic
    hinted = canvas.apply_ops(document, fixture["hints"])
    assert hinted.ops == [] and hinted.document == document
    assert hinted.hints == {"select": ["n_start", "n_ship"], "viewport": {"x": 0, "y": 0, "zoom": 1}}
    check_payload("ui.canvas.hint", {"surface_id": "s_c4a11e5d7b20", **hinted.hints})


def test_the_pages_facts_and_images_have_the_shapes_this_gateway_serves():
    cards = set(canvas_facts.card_refs(page("sample-document.json")))
    for name in ("sample-facts.json", "facts-update.json"):
        facts = page(name)
        assert set(facts) <= cards
        check_payload("ui.canvas.facts", {"surface_id": "s_c4a11e5d7b20", "facts": facts})
        for fact in facts.values():
            assert fact["status"] in canvas_facts.STATUSES and isinstance(fact["stale"], bool)
            assert set(fact) <= {"title", "status", "detail", "progress", "read_at", "stale"}
    for data_url in page("sample-images.json").values():
        header, encoded = data_url.split(",", 1)
        assert header == "data:image/png;base64" and canvas_images.sniff(base64.b64decode(encoded)) == "image/png"
