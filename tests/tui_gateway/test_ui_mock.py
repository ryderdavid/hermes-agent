"""MockStudio over the shared JSON-RPC surface (docs/ui-surfaces.md, part "Mock"; openspec mock-studio tasks
2.3, 2.4): ``mock_render`` and ``mock_edit`` through the real tool handlers, the real store and its
compare-and-set, with only the socket and the model replaced.

The shared fixtures are the oracle: every render case is stored or refused as its manifest says, and the patch
sequence r1 to r5 lands on exactly the expected fragment at every step.
"""

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.tui_gateway import test_ui_canvas as canvas_tests
from tui_gateway import server
from ui_surfaces import a2ui, mock, mock_comments
from ui_surfaces.store import SurfaceStore

gw = canvas_tests.gw  # the fixture of the canvas tests
FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "mock_studio"
MANIFEST = json.loads((FIXTURES / "manifest.json").read_text(encoding="utf-8"))
SEQUENCE = json.loads((FIXTURES / "patches" / "threads_sequence.json").read_text(encoding="utf-8"))
MOCK = {"schema": 1, "renderers": {"a2ui": {"versions": ["1.0"], "catalogs": [a2ui.HERMES_CATALOG_ID]},
                                   "canvas": {"versions": ["1"]}, "mock": {"versions": ["1"]}}}


def case(case_id: str) -> dict:
    return next(one for one in MANIFEST["cases"] if one["id"] == case_id)


def render_args(one: dict) -> dict:
    fragment = {key: (FIXTURES / path).read_text(encoding="utf-8") for key, path in one["fragment"].items()}
    return {**one["tool_args"], "fragment": fragment}


def tree_of(html: str, css: str) -> tuple:
    fragment = mock.parse_fragment(html, css)
    return _norm(fragment.tree), fragment.rules


def _norm(nodes: list) -> list:
    """Node trees compared as the sequence says: attributes as a set, whitespace-only text dropped."""
    out = []
    for node in nodes:
        if mock.is_element(node):
            out.append((node["tag"], frozenset(node["attrs"].items()), tuple(_norm(node["children"]))))
        elif node.strip():
            out.append(node)
    return out


@pytest.fixture
def mk(gw):
    """``render`` / ``edit``: one mock tool call inside a turn of a session, then the row flush a real turn does."""
    from tools.approval_context import reset_current_observability_context, set_current_observability_context
    from tools.mock_tools import _call
    gw.advertise(surfaces=MOCK)
    calls = {"n": 0}

    def tool(name, args, *, session_id="ui-1"):
        calls["n"] += 1
        call_id = f"call_{calls['n']}"
        key = gw.sessions[session_id]["session_key"]
        tokens = server._set_session_context(key, ui_session_id=session_id)
        ids = set_current_observability_context(tool_call_id=call_id)
        try:
            result = json.loads(_call(name, args))
        finally:
            reset_current_observability_context(ids)
            server._clear_session_context(tokens)
        gw.db.append_message(key, "assistant", "", tool_calls=[
            {"id": call_id, "type": "function", "function": {"name": name, "arguments": "{}"}}])
        gw.db.append_message(key, "tool", json.dumps(result), tool_name=name, tool_call_id=call_id)
        server._on_tool_progress(session_id, "tool.completed", name, None, None, result=json.dumps(result))
        return result

    def stored(name="coordinator-threads", key="chat"):
        return gw.store.find_by_name(key, name)

    return SimpleNamespace(render=lambda args, **kw: tool("mock_render", args, **kw),
                           edit=lambda args, **kw: tool("mock_edit", args, **kw), stored=stored, gw=gw)


# ── renders ─────────────────────────────────────────────────────────────────

RENDER_CASES = [one for one in MANIFEST["cases"] if one.get("tool") == "mock_render"]


@pytest.mark.parametrize("one", RENDER_CASES, ids=lambda one: one["id"])
def test_every_render_case_is_stored_or_refused_as_the_manifest_says(mk, one):
    result = mk.render(render_args(one))
    expect = one["expect"]
    surface = mk.stored(one["tool_args"]["name"])
    if expect["result"] == "accept":
        assert "error" not in result, result
        assert result["revision"] == surface.revision == expect["revision"]
        return
    assert "error" in result and surface is None  # nothing stored for a refused call
    if expect["result"] == "refuse_lint":
        assert result["reason"] == "lint_failed"
        assert [(f["rule"], sorted(f["mids"])) for f in result["failures"]] == [
            (f["rule"], sorted(f["mids"])) for f in expect["failures"]]
    else:
        assert (result["reason"], result["check"]) == ("structural", expect["check"])


def test_a_render_stores_the_sanitized_fragment_and_announces_it(mk):
    result = mk.render(render_args(case("crafted_coordinator_threads")))
    surface = mk.stored()
    assert result["targets"] == ["android-m3e"] and result["targets_source"] == "owner"
    assert surface.renderer == "mock" and surface.revision == 1 and surface.title == "Coordinator threads"
    payload = surface.payload
    assert set(payload) == {"pack", "targets", "targets_source", "tree", "rules", "ops", "waivers"}
    html = (FIXTURES / "crafted" / "coordinator_threads.html").read_text(encoding="utf-8")
    css = (FIXTURES / "crafted" / "coordinator_threads.css").read_text(encoding="utf-8")
    assert (_norm(payload["tree"]), payload["rules"]) == tree_of(html, css)
    snapshot = mk.gw.events("ui.surface.snapshot")[-1]["surface"]
    assert snapshot["surface_id"] == surface.surface_id and snapshot["renderer"] == "mock"
    assert snapshot["payload"]["comments"] == [] and snapshot["payload"]["next_comment"] == 1
    assert mk.stored().message_id is not None  # the tool-result row is the mock's transcript row


def test_a_second_render_with_the_same_name_is_refused_toward_mock_edit(mk):
    mk.render(render_args(case("crafted_coordinator_threads")))
    again = mk.render(render_args(case("crafted_coordinator_threads")))
    assert again["reason"] == "name_in_use" and "mock_edit with base_revision 1" in again["error"]


def test_too_many_surfaces_is_refused_and_stores_nothing(mk, monkeypatch):
    from ui_surfaces import store
    monkeypatch.setattr(store, "MAX_SURFACES_PER_CONVERSATION", 1)
    mk.gw.store.save("chat", "s_aaaaaaaaaaaa", name="card", renderer="a2ui", renderer_version="1.0",
                     catalog_id="c", title="t", fallback_text="f", actions=(), payload={"messages": []})
    result = mk.render(render_args(case("crafted_coordinator_threads")))
    assert result["reason"] == "too_many_surfaces" and mk.stored() is None


@pytest.mark.parametrize("field, value", [("fallback_text", ""), ("title", ""), ("name", "Bad Name"),
                                          ("fragment", "not a fragment"), ("pack", "watchos-11")])
def test_bad_arguments_are_refused_and_store_nothing(mk, field, value):
    args = {**render_args(case("crafted_coordinator_threads")), field: value}
    result = mk.render(args)
    assert "error" in result and mk.gw.store.list_for("chat") == []


def test_the_tools_refuse_a_waiver_field_as_unknown(mk):
    args = {**render_args(case("generic_slop")), "waivers": [{"rule": "SLOP-01", "reason": "brand"}]}
    result = mk.render(args)
    assert result["reason"] == "unknown_field" and result["field"] == "waivers" and mk.gw.store.list_for("chat") == []


# ── the patch sequence ──────────────────────────────────────────────────────

def test_the_patch_sequence_lands_on_every_expected_fragment(mk):
    """r1 to r5 with all eight ops, the refusals, a resolve-only call and markup stored as text."""
    assert "error" not in mk.render(render_args(case(SEQUENCE["render_case"])))
    for step in SEQUENCE["steps"]:
        surface = mk.stored()
        if "open_comments_before" in step:
            mock_comments.record(SurfaceStore(mk.gw.db), "chat", surface.surface_id,
                                 [(c["n"], c["element_id"], c["label"]) for c in step["open_comments_before"]])
        mk.gw.emitted.clear()
        result = mk.edit(step["tool_args"])
        expect, after = step["expect"], mk.stored()
        assert after.revision == expect["revision"], step["id"]
        html = (FIXTURES / expect["html"]).read_text(encoding="utf-8")
        css = (FIXTURES / expect["css"]).read_text(encoding="utf-8")
        assert (_norm(after.payload["tree"]), after.payload["rules"]) == tree_of(html, css), step["id"]
        snapshots = mk.gw.events("ui.surface.snapshot")
        if expect["result"] != "accept":
            assert "error" in result and not snapshots, step["id"]
            _check_refusal(result, expect)
            continue
        assert "error" not in result, (step["id"], result)
        if expect.get("new_revision", True):
            assert after.payload["ops"] == step["tool_args"]["ops"]
        for key in ("removed_mids", "changed_mids"):
            if key in expect:
                assert result[key] == expect[key], step["id"]
        if "resolved" in expect:
            assert result["resolved"] == expect["resolved"] == snapshots[-1]["resolved"]
        if "removed_mids" in expect:
            assert snapshots[-1]["removed_mids"] == expect["removed_mids"]
        if "open_comments_after" in expect:
            assert mock_comments.open_numbers(SurfaceStore(mk.gw.db), "chat", after.surface_id) == \
                expect["open_comments_after"]
        for mid, text in expect.get("text_of", {}).items():
            element = next(e for e, _d, _p in mock.iter_elements(after.payload["tree"]) if e["attrs"]["data-mid"] == mid)
            assert element["children"] == [text]
    assert mk.stored().revision == next(c for c in MANIFEST["cases"] if c["kind"] == "patch_sequence")["expect"][
        "final_revision"]


def _stale(result, expect):
    assert result["reason"] == "stale_revision" and result["revision"] == expect["current_revision"]
    assert f"revision {expect['current_revision']}" in result["error"]


def _unknown_mid(result, expect):
    assert result["reason"] == "unknown_mid" and result["mid"] == expect["unknown_mid"]
    assert result["nearest"][0] in expect["nearest_first_in"]


def _structural(result, expect):
    assert (result["check"], result["vector"]) == (expect["check"], expect["vector"])


def _lint_failed(result, expect):
    assert [(f["rule"], f["mids"]) for f in result["failures"]] == [(f["rule"], f["mids"]) for f in expect["failures"]]


def _unknown_field(result, expect):
    assert result["reason"] == "unknown_field" and result["field"] == expect["field"]


def _unknown_comment(result, expect):
    assert result["reason"] == "unknown_comment"
    assert (result["unknown"], result["open_comments"]) == (expect["unknown"], expect["open_comments"])


_REFUSALS = {"refuse_stale": _stale, "refuse_unknown_mid": _unknown_mid, "refuse_structural": _structural,
             "refuse_lint": _lint_failed, "refuse_unknown_field": _unknown_field,
             "refuse_unknown_comment": _unknown_comment}


def _check_refusal(result: dict, expect: dict) -> None:
    _REFUSALS[expect["result"]](result, expect)


def test_a_stale_edit_names_what_changed_and_keeps_the_newer_revision(mk):
    mk.render(render_args(case("crafted_coordinator_threads")))
    mk.edit({"name": "coordinator-threads", "base_revision": 1,
             "ops": [{"op": "replace_text", "mid": "row_2_title", "value": "Ship the size hint"}]})
    stale = mk.edit({"name": "coordinator-threads", "base_revision": 1,
                     "ops": [{"op": "replace_text", "mid": "row_1_title", "value": "Other"}]})
    assert stale["reason"] == "stale_revision" and stale["revision"] == 2 and stale["changed"] == ["row_2_title"]
    assert "changed: row_2_title" in stale["error"]
    assert mk.stored().revision == 2


def test_a_write_by_another_process_between_read_and_write_is_a_conflict(mk, monkeypatch):
    mk.render(render_args(case("crafted_coordinator_threads")))
    real = SurfaceStore.save
    raced = {"done": False}

    def racing(self, conversation, surface_id, **kw):
        if kw.get("expected_revision") is not None and not raced["done"]:
            raced["done"] = True  # another writer lands first
            current = self.get(conversation, surface_id)
            real(self, conversation, surface_id, **{**kw, "payload": current.payload, "expected_revision": None})
        return real(self, conversation, surface_id, **kw)
    monkeypatch.setattr(SurfaceStore, "save", racing)
    result = mk.edit({"name": "coordinator-threads", "base_revision": 1,
                      "ops": [{"op": "replace_text", "mid": "row_2_title", "value": "Mine"}]})
    assert result["reason"] == "stale_revision" and result["revision"] == 2
    assert mk.stored().revision == 2 and "Mine" not in json.dumps(mk.stored().payload)


def test_an_edit_of_a_name_that_is_no_mock_lists_the_mocks(mk):
    mk.render(render_args(case("crafted_coordinator_threads")))
    result = mk.edit({"name": "plan", "base_revision": 1, "ops": []})
    assert result["reason"] == "unknown_mock" and "coordinator-threads" in result["error"]


def test_a_mock_of_another_session_is_unknown_here(mk):
    mk.render(render_args(case("crafted_coordinator_threads")))
    result = mk.edit({"name": "coordinator-threads", "base_revision": 1, "ops": []}, session_id="ui-2")
    assert result["reason"] == "unknown_mock"


def test_ui_surface_get_returns_the_mock_with_its_comments(mk):
    mk.render(render_args(case("crafted_coordinator_threads")))
    surface = mk.stored()
    mock_comments.record(SurfaceStore(mk.gw.db), "chat", surface.surface_id, [(1, "row_1", "Fix the model picker")])
    got = mk.gw.call("ui.surface.get", surface_id=surface.surface_id)["result"]["surface"]
    assert got["payload"]["comments"] == [{"n": 1, "element_id": "row_1", "label": "Fix the model picker",
                                           "status": "open"}]
    assert got["payload"]["next_comment"] == 2 and got["payload"]["tree"] == surface.payload["tree"]


def test_no_fragment_text_reaches_a_log_record(mk, caplog):
    import logging
    args = render_args(case("crafted_coordinator_threads"))
    args["fallback_text"] = "FALLBACK-MARKER-7731"
    with caplog.at_level(logging.DEBUG):
        mk.render(args)
        mk.render(render_args(case("generic_slop")))
    assert "reason=created" in caplog.text and "reason=lint_failed" in caplog.text
    assert "FALLBACK-MARKER-7731" not in caplog.text and "Fix the model picker" not in caplog.text

