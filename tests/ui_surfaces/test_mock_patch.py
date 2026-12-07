"""``data-mid`` patches on a mock (openspec mock-studio design MS6; tasks 2.3): each operation, atomic
batches, inserted subtrees through the structural checks, unknown ids refused with the nearest ones."""

import copy
import json

import pytest

from ui_surfaces import mock, mock_patch

HTML = ('<header class="pk-chrome" data-mid="bar"><h1 data-mid="title">Runner pool</h1></header>'
        '<ul class="pk-list" data-mid="list"><li class="pk-row" data-mid="row_1"><span data-mid="row_1_name">mac-studio'
        '</span></li><li class="pk-row" data-mid="row_2"><span data-mid="row_2_name">linux-x64-03</span></li>'
        '<li class="pk-row" data-mid="row_3"><span data-mid="row_3_name">linux-arm-01</span></li></ul>'
        '<svg viewBox="0 0 10 10" data-mid="chart"><rect x="0" y="0" width="1" height="1" data-mid="bar_1"/></svg>'
        '<button class="pk-button" data-mid="add"><i class="pk-icon" data-icon="plus" data-mid="add_icon"></i>Add runner'
        '</button>')
CSS = ".pk-row { display: grid; }"


@pytest.fixture
def frag():
    return mock.parse_fragment(HTML, CSS)


def apply(frag, *ops):
    return mock_patch.apply_ops(frag.tree, frag.rules, list(ops))


def find(tree, mid):
    return next(e for e, _d, _p in mock.iter_elements(tree) if e["attrs"].get("data-mid") == mid)


def child_mids(tree, mid):
    return [c["attrs"]["data-mid"] for c in find(tree, mid)["children"] if mock.is_element(c)]


def test_replace_text_changes_only_the_elements_own_text(frag):
    patched = apply(frag, {"op": "replace_text", "mid": "add", "value": "Add a runner"})
    button = find(patched.tree, "add")
    assert [c if isinstance(c, str) else c["tag"] for c in button["children"]] == ["i", "Add a runner"]
    assert patched.changed_mids == ["add"]


def test_a_264_byte_replace_text_batch_changes_only_its_element(frag):
    ops = [{"op": "replace_text", "mid": "row_2_name", "value": "linux-x64-03, building hermes-material "}]
    batch = json.dumps({"name": "runner-pool", "base_revision": 1, "ops": ops})
    ops[0]["value"] += "y" * (264 - len(batch.encode()))
    assert len(json.dumps({"name": "runner-pool", "base_revision": 1, "ops": ops}).encode()) == 264
    patched = apply(frag, *ops)
    assert patched.changed_mids == ["row_2_name"] and not patched.added_mids and not patched.removed_mids
    before = {e["attrs"]["data-mid"]: e for e, _d, _p in mock.iter_elements(frag.tree)}
    for element, _d, _p in mock.iter_elements(patched.tree):
        mid = element["attrs"]["data-mid"]
        if mid not in ("row_2_name", "row_2", "list"):
            assert element == before[mid], mid
    assert patched.rules == frag.rules


def test_set_attr_and_remove_attr(frag):
    patched = apply(frag, {"op": "set_attr", "mid": "row_1", "name": "aria-current", "value": "true"},
                    {"op": "set_attr", "mid": "chart", "name": "viewbox", "value": "0 0 20 20"},
                    {"op": "remove_attr", "mid": "row_2", "name": "class"})
    assert find(patched.tree, "row_1")["attrs"]["aria-current"] == "true"
    assert find(patched.tree, "chart")["attrs"]["viewBox"] == "0 0 20 20"
    assert "class" not in find(patched.tree, "row_2")["attrs"]


@pytest.mark.parametrize("op, check", [
    ({"op": "set_attr", "mid": "row_1", "name": "onclick", "value": "x()"}, "S1"),
    ({"op": "set_attr", "mid": "row_1", "name": "style", "value": "color: red"}, "S3"),
    ({"op": "set_attr", "mid": "row_1", "name": "data-x\" onclick=\"y", "value": "1"}, None),
    ({"op": "set_css", "css": ".a { background: url(https://x/y.png); }"}, "S1"),
    ({"op": "insert_subtree", "parent_mid": "list", "index": 0,
      "html": '<li data-mid="row_9"><img src="https://x/a.png" alt="a" data-mid="row_9_img"></li>'}, "S1"),
    ({"op": "insert_subtree", "parent_mid": "list", "index": 0, "html": '<li data-mid="row_1">dup</li>'}, "S2"),
    ({"op": "insert_subtree", "parent_mid": "list", "index": 0, "html": "<li>no mid</li>"}, "S2"),
    ({"op": "replace_subtree", "mid": "row_1", "html": '<marquee data-mid="row_1">x</marquee>'}, "S3")])
def test_what_an_operation_brings_in_passes_the_structural_checks(frag, op, check):
    with pytest.raises((mock.FragmentRefused, mock_patch.PatchRefused)) as caught:
        apply(frag, op)
    if check is None:
        assert caught.value.code == "invalid_op"
    else:
        assert caught.value.check == check


def test_data_mid_cannot_be_set_or_removed(frag):
    for op in ({"op": "set_attr", "mid": "row_1", "name": "data-mid", "value": "row_x"},
               {"op": "remove_attr", "mid": "row_1", "name": "data-mid"}):
        with pytest.raises(mock_patch.PatchRefused):
            apply(frag, op)


def test_replace_subtree_and_insert_by_index_or_before_mid(frag):
    patched = apply(frag, {"op": "replace_subtree", "mid": "row_3", "html": '<li data-mid="row_3b">gone</li>'},
                    {"op": "insert_subtree", "parent_mid": "list", "index": 3, "html": '<li data-mid="row_4">4</li>'},
                    {"op": "insert_subtree", "parent_mid": "list", "before_mid": "row_1", "html": '<li data-mid="row_0">0</li>'},
                    {"op": "insert_subtree", "parent_mid": "chart", "index": 1,
                     "html": '<circle cx="5" cy="5" r="1" data-mid="dot"/>'})
    assert child_mids(patched.tree, "list") == ["row_0", "row_1", "row_2", "row_3b", "row_4"]
    assert find(patched.tree, "dot")["ns"] == "svg"
    assert patched.removed_mids == ["row_3", "row_3_name"] and patched.added_mids == ["row_0", "row_3b", "row_4", "dot"]


def test_remove_lists_the_whole_subtree(frag):
    patched = apply(frag, {"op": "remove", "mid": "row_2"})
    assert patched.removed_mids == ["row_2", "row_2_name"] and child_mids(patched.tree, "list") == ["row_1", "row_3"]


def test_move_counts_the_index_without_the_moved_element(frag):
    patched = apply(frag, {"op": "move", "mid": "row_3", "parent_mid": "list", "index": 0})
    assert child_mids(patched.tree, "list") == ["row_3", "row_1", "row_2"]
    patched = apply(frag, {"op": "move", "mid": "row_1", "parent_mid": "list", "index": 2})
    assert child_mids(patched.tree, "list") == ["row_2", "row_3", "row_1"]
    with pytest.raises(mock_patch.PatchRefused):
        apply(frag, {"op": "move", "mid": "list", "parent_mid": "row_1", "index": 0})
    with pytest.raises(mock_patch.PatchRefused):
        apply(frag, {"op": "move", "mid": "row_1", "parent_mid": "list", "index": 3})


def test_set_css_replaces_the_stylesheet(frag):
    patched = apply(frag, {"op": "set_css", "css": "h1 { color: var(--pk-primary); }"})
    assert patched.rules == [{"selector": "h1", "declarations": [["color", "var(--pk-primary)"]]}] and patched.css_changed


def test_a_batch_is_atomic_and_never_changes_its_inputs(frag):
    before = copy.deepcopy(frag)
    with pytest.raises(mock_patch.PatchRefused) as caught:
        apply(frag, {"op": "replace_text", "mid": "title", "value": "Runners"},
              {"op": "replace_text", "mid": "row_9_name", "value": "x"})
    assert caught.value.code == "unknown_mid" and caught.value.data["index"] == 1
    assert caught.value.data["nearest"][0] in ("row_1_name", "row_2_name", "row_3_name")
    assert frag == before


@pytest.mark.parametrize("op", [{"op": "rename", "mid": "x"}, {"op": "remove"}, {"op": "remove", "mid": "row_1", "x": 1},
                                {"op": "insert_subtree", "parent_mid": "list", "html": "<li data-mid='a'>a</li>"},
                                {"op": "insert_subtree", "parent_mid": "list", "index": 9, "html": "<li data-mid='a'>a</li>"},
                                {"op": "replace_text", "mid": "title", "value": 5}, "not an op"])
def test_malformed_operations_are_invalid(frag, op):
    with pytest.raises(mock_patch.PatchRefused) as caught:
        apply(frag, op)
    assert caught.value.code == "invalid_op"


def test_the_result_is_checked_against_the_limits(frag):
    rows = "".join(f'<li data-mid="n{n}">x</li>' for n in range(400))
    with pytest.raises(mock.FragmentRefused) as caught:
        apply(frag, {"op": "insert_subtree", "parent_mid": "list", "index": 0, "html": rows})
    assert caught.value.vector == "too_many_elements"
