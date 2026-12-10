"""What only the owner decides about a mock, and what the agent closes (openspec mock-studio MS3b, MS4a, MS6,
MS7, MS9; tasks 2.8, 2.11, 2.12, 2.13): waivers through ``ui.mock.waive`` (never a tool field), kept target
platforms, comment closing with ``resolves``, and the standalone export on request."""

import pytest

from tests.tui_gateway import test_ui_canvas as canvas_tests
from tests.tui_gateway import test_ui_mock as mock_tests
from tests.tui_gateway.test_ui_mock import case, render_args
from tools.design_artifact_store import check_standalone
from tui_gateway import server
from ui_surfaces import mock_comments
from ui_surfaces.store import SurfaceStore

gw = canvas_tests.gw
mk = mock_tests.mk  # the fixture of the mock tests
BRAND = "the emoji is the brand"


def _waive(mk, **params):
    return mk.gw.call("ui.mock.waive", **params)


def _open(mk, surface):
    return mock_comments.open_numbers(SurfaceStore(mk.gw.db), "chat", surface.surface_id)


# ── 2.11 owner waivers ──────────────────────────────────────────────────────

def test_a_waiver_turns_a_refused_render_into_revision_1_and_the_next_turn_is_told(mk):
    refused = mk.render(render_args(case("slop_01_emoji_icon")))
    assert [f["rule"] for f in refused["failures"]] == ["SLOP-01"]
    assert mk.gw.events("ui.mock.refused")[-1]["failures"][0]["rule"] == "SLOP-01"

    done = _waive(mk, name="runner-pool", rule="SLOP-01", reason=BRAND)["result"]

    surface = mk.stored("runner-pool")
    assert done == {"stored": True, "revision": 1, "surface_id": surface.surface_id}
    assert [(w["rule"], w["reason"]) for w in surface.payload["waivers"]] == [("SLOP-01", BRAND)]
    assert mk.gw.events("ui.surface.snapshot")[-1]["surface"]["surface_id"] == surface.surface_id
    note = server._surface_context_note(mk.gw.sessions["ui-1"], "next message")
    assert note.startswith("[mock waiver]") and "SLOP-01" in note and BRAND in note
    assert server._surface_context_note(mk.gw.sessions["ui-1"], "next message") == ""  # one turn only


def test_an_edit_keeps_the_waiver_and_a_new_mock_does_not_get_it(mk):
    mk.render(render_args(case("slop_01_emoji_icon")))
    _waive(mk, name="runner-pool", rule="SLOP-01", reason=BRAND)
    edited = mk.edit({"name": "runner-pool", "base_revision": 1,
                      "ops": [{"op": "replace_text", "mid": "title", "value": "Build runners"}]})
    assert "error" not in edited and edited["waived_by_owner"] == ["SLOP-01"]
    assert [w["rule"] for w in mk.stored("runner-pool").payload["waivers"]] == ["SLOP-01"]
    other = mk.render({**render_args(case("slop_01_emoji_icon")), "name": "runner-pool-2"})
    assert [f["rule"] for f in other["failures"]] == ["SLOP-01"]


def test_a_waiver_with_other_rules_still_failing_stores_nothing_and_says_what_is_left(mk):
    mk.render(render_args(case("generic_slop")))
    left = _waive(mk, name="generic-dashboard", rule="SLOP-01", reason=BRAND)["result"]
    assert left["stored"] is False and "SLOP-01" not in [f["rule"] for f in left["failures"]]
    assert mk.stored("generic-dashboard") is None


@pytest.mark.parametrize("rule", ["S1", "S2", "S3", "SLOP-99"])
def test_structural_checks_cannot_be_waived(mk, rule):
    mk.render(render_args(case("s1_script")))
    refused = _waive(mk, name="guide-camera", rule=rule, reason="please")
    assert refused["error"]["data"]["reason"] == "not_waivable"
    assert _waive(mk, name="guide-camera", rule="SLOP-01", reason="please")["error"]["data"]["reason"] == \
        "no_refused_attempt"  # a structural refusal leaves no attempt to store


@pytest.mark.parametrize("reason", ["", "x" * 201])
def test_a_waiver_needs_a_reason(mk, reason):
    mk.render(render_args(case("slop_01_emoji_icon")))
    assert _waive(mk, name="runner-pool", rule="SLOP-01", reason=reason)["error"]["data"]["reason"] == "invalid_reason"


def test_removing_a_waiver_makes_the_next_edit_lint_in_full(mk):
    mk.render(render_args(case("slop_01_emoji_icon")))
    _waive(mk, name="runner-pool", rule="SLOP-01", reason=BRAND)
    surface = mk.stored("runner-pool")
    removed = mk.gw.call("ui.mock.unwaive", surface_id=surface.surface_id, rule="SLOP-01")["result"]
    assert removed["revision"] == 2 and mk.stored("runner-pool").payload["waivers"] == []
    again = mk.edit({"name": "runner-pool", "base_revision": 2,
                     "ops": [{"op": "replace_text", "mid": "title", "value": "Build runners"}]})
    assert [f["rule"] for f in again["failures"]] == ["SLOP-01"] and mk.stored("runner-pool").revision == 2


def test_a_refused_edit_can_be_waived_into_the_next_revision(mk):
    mk.render(render_args(case("lint_control")))
    refused = mk.edit({"name": "runner-pool", "base_revision": 1,
                       "ops": [{"op": "replace_text", "mid": "title", "value": "Dashboard"}]})
    assert refused["reason"] == "lint_failed"
    surface = mk.stored("runner-pool")
    done = _waive(mk, surface_id=surface.surface_id, rule="SLOP-07", reason="the product is called Dashboard")
    assert done["result"]["stored"] is True and mk.stored("runner-pool").revision == 2


# ── 2.12 target platforms ───────────────────────────────────────────────────

def _flutter_android_fork(root):
    (root / "pubspec.yaml").write_text("name: app\ndependencies:\n  flutter:\n    sdk: flutter\n", encoding="utf-8")
    for folder in ("android/app/src/main", "ios/Runner", "macos/Runner", ".github/workflows"):
        (root / folder).mkdir(parents=True, exist_ok=True)
    (root / ".github/workflows/release.yml").write_text("steps:\n  - run: flutter build apk --release\n", encoding="utf-8")


def test_targets_are_inferred_from_the_sessions_project_and_the_model_is_told_why(mk):
    _flutter_android_fork(mk.gw.work)
    args = render_args(case("crafted_coordinator_threads"))
    del args["targets"]
    result = mk.render(args)
    assert result["targets"] == ["android-m3e"] and result["targets_source"] == "inferred"
    assert "targets: android-m3e, from the project's build files" in result["message"]


def test_a_model_target_the_owner_and_project_never_named_is_refused(mk):
    _flutter_android_fork(mk.gw.work)
    args = {**render_args(case("lint_control")), "targets": ["ios-26"]}
    refused = mk.render(args)
    assert refused["reason"] == "targets_not_allowed" and refused["allowed"] == ["android-m3e"]
    mk.gw.db.append_message("chat", "user", "This one is for the iPhone too.")
    assert mk.render(args)["targets_source"] == "owner"  # the owner named it in this chat


def test_the_owner_keeps_a_platform_on_the_next_revision(mk):
    mk.render(render_args(case("crafted_coordinator_threads")))
    surface = mk.stored()
    kept = mk.gw.call("ui.mock.targets", surface_id=surface.surface_id, targets=["android-m3e", "macos-26"])["result"]
    stored = mk.stored()
    assert kept["revision"] == 2 and stored.payload["targets"] == ["android-m3e", "macos-26"]
    assert stored.payload["targets_source"] == "owner" and stored.payload["tree"] == surface.payload["tree"]
    assert mk.gw.call("ui.mock.targets", surface_id=surface.surface_id, targets=["watchos"])["error"]["code"] == 4000


# ── 2.13 comment closing ────────────────────────────────────────────────────

def _with_comments(mk, *entries):
    mk.render(render_args(case("crafted_coordinator_threads")))
    surface = mk.stored()
    mock_comments.record(SurfaceStore(mk.gw.db), "chat", surface.surface_id, list(entries))
    return surface


def test_two_comments_closed_with_an_edit_and_the_third_stays_open(mk):
    surface = _with_comments(mk, (1, "row_1", "A"), (2, "row_2", "B"), (3, "row_3_title", "C"))
    result = mk.edit({"name": "coordinator-threads", "base_revision": 1,
                      "ops": [{"op": "replace_text", "mid": "row_3_title", "value": "Retitled"}],
                      "resolves": [{"n": 1, "reply": "Done."}, {"n": 2, "reply": "Kept: it matches the hardware."}]})
    assert result["resolved"] == [{"n": 1, "reply": "Done."}, {"n": 2, "reply": "Kept: it matches the hardware."}]
    assert _open(mk, surface) == [3]  # its part changed, but only a listed number closes a comment
    assert mk.gw.events("ui.surface.snapshot")[-1]["resolved"] == result["resolved"]
    got = mk.gw.call("ui.surface.get", surface_id=surface.surface_id)["result"]["surface"]["payload"]["comments"]
    assert [(c["n"], c["status"], c.get("reply")) for c in got] == [
        (1, "done", "Done."), (2, "done", "Kept: it matches the hardware."), (3, "open", None)]


def test_one_comment_closed_with_empty_ops_keeps_the_revision(mk):
    surface = _with_comments(mk, (1, "row_1", "A"))
    result = mk.edit({"name": "coordinator-threads", "base_revision": 1, "ops": [],
                      "resolves": [{"n": 1, "reply": "kept as is: the label must match the hardware"}]})
    assert result["revision"] == 1 and mk.stored().revision == 1 and _open(mk, surface) == []


def test_an_unknown_number_is_refused_and_nothing_is_applied(mk):
    surface = _with_comments(mk, (1, "row_1", "A"))
    refused = mk.edit({"name": "coordinator-threads", "base_revision": 1,
                       "ops": [{"op": "replace_text", "mid": "row_1_title", "value": "x"}],
                       "resolves": [{"n": 1, "reply": "Done."}, {"n": 9, "reply": "Done."}]})
    assert refused["reason"] == "unknown_comment" and refused["open_comments"] == [1]
    assert mk.stored().revision == 1 and _open(mk, surface) == [1]


@pytest.mark.parametrize("resolves", [[{"n": 1, "reply": ""}], [{"n": 1, "reply": "x" * 201}],
                                      [{"n": 1, "reply": "two\nlines"}], [{"n": "1", "reply": "x"}]])
def test_a_reply_is_one_line_of_1_to_200_characters(mk, resolves):
    _with_comments(mk, (1, "row_1", "A"))
    assert mk.edit({"name": "coordinator-threads", "base_revision": 1, "ops": [], "resolves": resolves})[
        "reason"] == "invalid_resolves"


def test_a_remove_op_lists_the_id_in_removed_mids(mk):
    _with_comments(mk, (1, "row_5", "Old row"))
    result = mk.edit({"name": "coordinator-threads", "base_revision": 1, "ops": [{"op": "remove", "mid": "row_5"}]})
    assert result["removed_mids"][0] == "row_5" and mk.gw.events("ui.surface.snapshot")[-1]["removed_mids"][0] == "row_5"


def test_a_reopened_comment_arrives_under_a_new_number(mk):
    surface = _with_comments(mk, (1, "row_1", "A"))
    mk.edit({"name": "coordinator-threads", "base_revision": 1, "ops": [], "resolves": [{"n": 1, "reply": "Done."}]})
    store = SurfaceStore(mk.gw.db)
    assert mock_comments.next_number(store, "chat", surface.surface_id) == 2
    mock_comments.record(store, "chat", surface.surface_id, [(1, "row_1", "A again"), (2, "row_1", "A")])
    assert _open(mk, surface) == [2]  # number 1 stays the closed comment it named


# ── 2.8 export on request ───────────────────────────────────────────────────

def test_an_export_on_request_is_one_standalone_file_with_no_script(mk):
    mk.render(render_args(case("crafted_astro_sequencer_hud")))
    from hermes_constants import get_hermes_home
    from ui_surfaces.mock_export import export_path
    assert not export_path(get_hermes_home(), "astro-sequencer-hud", 1).exists()  # nothing is exported unasked
    result = mk.edit({"name": "astro-sequencer-hud", "base_revision": 1, "ops": [], "export": True})
    assert result["revision"] == 1 and result["media"] == f"MEDIA:{result['path']}"
    from pathlib import Path
    document = Path(result["path"]).read_text(encoding="utf-8")
    assert check_standalone(document).ok
    assert "<script" not in document.lower() and "script-src 'none'" in document
    assert 'data-mid="slot_5"' in document and "H-alpha" in document
    assert Path(result["path"]).parts[-4:-1] == ("cache", "documents", "mocks")
