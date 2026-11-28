"""The canvas document and its operations (docs/ui-surfaces.md, part "Canvas"): what is checked, what is
kept untouched, the limits, each operation and each refusal, and that a batch is all or nothing."""

import copy
import json

import pytest

from ui_surfaces import canvas, limits
from ui_surfaces.canvas import CanvasRefused, apply_ops

STROKE = {"id": "s1", "kind": "stroke", "label": "", "points": [[0, 0], [4.5, 9]], "pressure": 0.25,
          "future": {"nested": [1, {"deep": None}]}, "data": {"k": "v"}}
DOC = {"schema": 1, "elements": [
    {"id": "g1", "kind": "group", "label": "Backend", "x": 0, "y": 0, "w": 400, "h": 300},
    {"id": "n1", "kind": "node", "label": "API", "x": 20, "y": 20, "w": 160, "h": 60, "parent": "g1", "tone": "ok",
     "data": {"owner": "me"}, "zz_unknown": [1, 2]},
    {"id": "n2", "kind": "node", "label": "DB", "x": 220, "y": 20, "w": 160, "h": 60, "parent": "g1"},
    {"id": "e1", "kind": "edge", "label": "reads", "source": "n1", "target": "n2"},
    STROKE,
], "engine_data": {"engine": "other-engine", "version": "9", "data": {"zoomHints": [1, 2, 3]}}}


def node(element_id, **over):
    return {"id": element_id, "kind": "node", "label": element_id, "x": 0, "y": 0, "w": 10, "h": 10, **over}


def refused(document, ops) -> dict:
    before = copy.deepcopy(document)
    with pytest.raises(CanvasRefused) as info:
        apply_ops(document, ops)
    assert document == before  # the input is never touched
    return info.value.data


def test_a_valid_document_passes_and_round_trips_unchanged():
    assert canvas.check_document(DOC) is DOC
    assert json.loads(canvas.dumps(DOC)) == DOC
    assert apply_ops(DOC, []).document == DOC


def test_unknown_kinds_fields_data_and_foreign_engine_data_survive_an_edit_byte_for_byte():
    edited = apply_ops(DOC, [{"op": "update", "id": "n2", "patch": {"label": "Database"}},
                             {"op": "create", "element": node("n3")}, {"op": "delete", "id": "n3"}]).document

    kept = {element["id"]: element for element in edited["elements"]}
    assert canvas.dumps(kept["s1"]) == canvas.dumps(STROKE)
    assert canvas.dumps(kept["n1"]) == canvas.dumps(DOC["elements"][1])  # data and an unknown field
    assert canvas.dumps(edited["engine_data"]) == canvas.dumps(DOC["engine_data"])
    assert [e["id"] for e in edited["elements"]] == ["g1", "n1", "n2", "e1", "s1"]
    # An unknown kind can be created, patched in fields nobody knows, and is not given geometry rules.
    made = apply_ops(DOC, [{"op": "create", "element": {"id": "s2", "kind": "stroke", "label": "", "pts": [1]}},
                           {"op": "update", "id": "s2", "patch": {"pts": [1, 2], "w": "wide"}}]).document
    assert made["elements"][-1] == {"id": "s2", "kind": "stroke", "label": "", "pts": [1, 2], "w": "wide"}


def test_create_appends_the_element_and_fills_an_absent_label():
    applied = apply_ops(DOC, [{"op": "create", "element": {"id": "n9", "kind": "note", "x": 1, "y": 2, "w": 3, "h": 4}}])

    assert applied.document["elements"][-1] == {"id": "n9", "kind": "note", "x": 1, "y": 2, "w": 3, "h": 4, "label": ""}
    assert applied.ops == [{"op": "create", "element": applied.document["elements"][-1]}]


def test_update_sets_fields_and_null_removes_an_optional_one():
    document = apply_ops(DOC, [{"op": "update", "id": "n1", "patch": {"label": "Gateway", "x": 40, "tone": None,
                                                                    "parent": None, "note": "new field"}}]).document

    n1 = document["elements"][1]
    assert (n1["label"], n1["x"], n1["note"]) == ("Gateway", 40, "new field")
    assert "tone" not in n1 and "parent" not in n1
    assert refused(DOC, [{"op": "update", "id": "n1", "patch": {"kind": "note"}}])["reason"] == "invalid_op"
    assert refused(DOC, [{"op": "update", "id": "n1", "patch": {"id": "n7"}}])["reason"] == "invalid_op"
    assert refused(DOC, [{"op": "update", "id": "n1", "patch": {"x": None}}])["reason"] == "invalid_op"  # required


def test_delete_cascades_to_edges_and_clears_parent_on_children():
    document = apply_ops(DOC, [{"op": "delete", "id": "g1"}]).document
    assert all("parent" not in element for element in document["elements"])
    assert [e["id"] for e in document["elements"]] == ["n1", "n2", "e1", "s1"]

    document = apply_ops(DOC, [{"op": "delete", "id": "n1"}]).document
    assert [e["id"] for e in document["elements"]] == ["g1", "n2", "s1"]  # the edge went with its end


def test_connect_is_shorthand_for_creating_an_edge():
    applied = apply_ops(DOC, [{"op": "connect", "id": "e2", "source": "n2", "target": "n1", "label": "then"},
                              {"op": "connect", "id": "e3", "source": "n1", "target": "s1", "directed": False}])

    assert applied.document["elements"][-2:] == [
        {"id": "e2", "source": "n2", "target": "n1", "label": "then", "kind": "edge"},
        {"id": "e3", "source": "n1", "target": "s1", "directed": False, "kind": "edge", "label": ""}]
    assert applied.ops[0] == {"op": "connect", "id": "e2", "source": "n2", "target": "n1", "label": "then"}
    assert refused(DOC, [{"op": "connect", "id": "e4", "source": "n1", "target": "e1"}])["reason"] == "invalid_op"


def test_hints_change_nothing_and_are_returned_apart():
    applied = apply_ops(DOC, [{"op": "select", "ids": ["n1", "n2"]}, {"op": "set_viewport", "x": 5, "y": 6, "zoom": 1.5}])

    assert applied.document == DOC and applied.ops == []
    assert applied.hints == {"select": ["n1", "n2"], "viewport": {"x": 5, "y": 6, "zoom": 1.5}}
    assert not canvas.has_document_ops([{"op": "select", "ids": []}]) and canvas.has_document_ops([{"op": "delete"}])
    assert refused(DOC, [{"op": "set_viewport", "x": 0, "y": 0, "zoom": 0}])["reason"] == "invalid_op"
    assert refused(DOC, [{"op": "select", "ids": "n1"}])["reason"] == "invalid_op"


@pytest.mark.parametrize("ops, expect", [
    ([{"op": "update", "id": "nope", "patch": {}}], {"reason": "unknown_element", "id": "nope", "index": 0}),
    ([{"op": "delete", "id": "nope"}], {"reason": "unknown_element", "id": "nope", "index": 0}),
    ([{"op": "connect", "id": "e9", "source": "n1", "target": "gone"}],
     {"reason": "unknown_element", "id": "gone", "index": 0}),
    ([{"op": "create", "element": node("x1", parent="gone")}], {"reason": "unknown_element", "id": "gone", "index": 0}),
    ([{"op": "create", "element": node("n1")}], {"reason": "duplicate_element", "id": "n1", "index": 0}),
    ([{"op": "connect", "id": "e1", "source": "n1", "target": "n2"}], {"reason": "duplicate_element", "id": "e1", "index": 0}),
])
def test_unknown_and_duplicate_ids_are_refused_with_the_id(ops, expect):
    assert refused(DOC, ops) == expect


@pytest.mark.parametrize("op", [
    "not an object", {"no": "op"}, {"op": "explode", "id": "n1"}, {"op": "create"},
    {"op": "create", "element": {"id": "Bad Id", "kind": "node", "label": "", "x": 0, "y": 0, "w": 1, "h": 1}},
    {"op": "create", "element": {"id": "ok", "kind": "", "label": ""}},
    {"op": "create", "element": node("ok", label="x" * 501)},
    {"op": "create", "element": node("ok", data={"blob": "x" * 2100})},
    {"op": "create", "element": node("ok", data=[1])},
    {"op": "create", "element": node("ok", x="12")},
    {"op": "create", "element": node("ok", w=-1)},
    {"op": "create", "element": node("ok", tone="loud")},
    {"op": "create", "element": node("ok", shape="star")},
    {"op": "create", "element": node("ok", parent="n1")},  # a node is not a group
    {"op": "create", "element": {"id": "ok", "kind": "image", "label": "", "x": 0, "y": 0, "w": 1, "h": 1}},
    {"op": "create", "element": {"id": "ok", "kind": "image", "label": "", "x": 0, "y": 0, "w": 1, "h": 1,
                                 "image_id": "../../etc/passwd"}},
    {"op": "create", "element": {"id": "ok", "kind": "card", "label": "", "x": 0, "y": 0, "w": 1, "h": 1}},
    {"op": "create", "element": {"id": "ok", "kind": "card", "label": "", "x": 0, "y": 0, "w": 1, "h": 1,
                                 "ref": {"kind": "thread"}}},
    {"op": "create", "element": {"id": "ok", "kind": "edge", "label": "", "source": "n1"}},
    {"op": "update", "id": "n1"}, {"op": "update", "id": "g1", "patch": {"parent": "g1"}},
    {"op": "delete"},
])
def test_an_invalid_operation_is_refused_with_its_index_and_a_message(op):
    data = refused(DOC, [{"op": "select", "ids": []}, op])

    assert data["reason"] == "invalid_op" and data["index"] == 1
    assert isinstance(data["message"], str) and data["message"]


def test_a_batch_with_one_bad_operation_changes_nothing():
    good = [{"op": "create", "element": node("n5")}, {"op": "update", "id": "n1", "patch": {"label": "changed"}},
            {"op": "delete", "id": "n2"}]

    data = refused(DOC, [*good, {"op": "delete", "id": "missing"}])

    assert data == {"reason": "unknown_element", "id": "missing", "index": 3}
    assert len(apply_ops(DOC, good).document["elements"]) == 4  # the same operations alone are fine


def test_the_limits_are_the_contracts():
    assert limits.CANVAS_LIMITS == {
        "elements": 500, "document bytes": 262144, "operations per batch": 200, "images per canvas": 20,
        "image bytes": 5242880, "image types": ["image/png", "image/jpeg", "image/webp"]}


def test_element_document_and_batch_limits_are_refused_by_name():
    empty = canvas.empty_document()
    full = {"schema": 1, "elements": [node(f"n{i}") for i in range(500)]}
    assert canvas.check_document(full) is full
    assert refused(full, [{"op": "create", "element": node("one_more")}]) == {
        "reason": "limit_exceeded", "limit": "elements", "max": 500}
    assert len(apply_ops(full, [{"op": "delete", "id": "n0"}, {"op": "create", "element": node("swap")}]).document["elements"]) == 500

    heavy = [{"op": "create", "element": node(f"n{i}", label="x" * 500, data={"pad": "y" * 1900})} for i in range(120)]
    assert refused(empty, heavy) == {"reason": "limit_exceeded", "limit": "document bytes", "max": 262144}

    many = [{"op": "select", "ids": []}] * 201
    assert refused(empty, many) == {"reason": "limit_exceeded", "limit": "operations per batch", "max": 200}
    assert apply_ops(empty, many[:200]).ops == []
    assert refused(empty, {"op": "create"})["reason"] == "invalid_op"  # not a list


def test_check_document_refuses_a_malformed_stored_document():
    for bad in ({"schema": 2, "elements": []}, {"schema": 1}, {"schema": 1, "elements": [], "engine_data": []},
                {"schema": 1, "elements": [node("a"), node("a")]},
                {"schema": 1, "elements": [{"id": "e", "kind": "edge", "label": "", "source": "x", "target": "y"}]}):
        with pytest.raises(CanvasRefused):
            canvas.check_document(bad)


def test_changed_ids_lists_created_changed_and_deleted_up_to_fifty():
    after = apply_ops(DOC, [{"op": "update", "id": "n2", "patch": {"x": 1}}, {"op": "delete", "id": "n1"},
                            {"op": "create", "element": node("n8")}]).document

    assert canvas.changed_ids(DOC, after) == ["n2", "n8", "n1", "e1"]
    assert canvas.changed_ids(DOC, DOC) == []
    assert canvas.changed_ids(None, DOC) == ["g1", "n1", "n2", "e1", "s1"]  # the base is no longer kept
    big = {"schema": 1, "elements": [node(f"n{i}") for i in range(80)]}
    assert len(canvas.changed_ids(canvas.empty_document(), big)) == 50


def test_the_summary_counts_kinds_and_names_up_to_ten_labels():
    assert canvas.summary("Plan", canvas.empty_document()) == 'Canvas "Plan": empty.'
    assert canvas.summary("Plan", DOC) == 'Canvas "Plan": 2 nodes, 1 group, 1 edge, 1 other. Labels: Backend; API; DB.'
    many = {"schema": 1, "elements": [node(f"n{i}", label=f"Step {i}") for i in range(14)]}
    text = canvas.summary("Steps", many)
    assert text.startswith('Canvas "Steps": 14 nodes. Labels: Step 0; ') and "Step 9" in text and "Step 10" not in text
