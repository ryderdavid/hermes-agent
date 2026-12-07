"""Who is offered ``mock_render`` and ``mock_edit`` (openspec mock-studio requirement "MockStudio is negotiated
separately", tasks 2.5): only a session whose viewer draws renderer ``mock`` (``ui.mock``) and whose turn runs
on a model allowed to draw surfaces. A local-model agent never gets them, and a fallback onto a local model
has its mock writes refused like every surface tool's."""

import json
from types import SimpleNamespace

import pytest

from tests.tui_gateway import test_ui_canvas as canvas_tests
from tests.tui_gateway import test_ui_mock as mock_tests
from tests.tui_gateway.test_ui_mock import MOCK, case, render_args
from tui_gateway import server
from ui_surfaces import a2ui, service

gw = canvas_tests.gw
mk = mock_tests.mk  # the fixture of the mock tests
NO_MOCK = {"schema": 1, "renderers": {"a2ui": {"versions": ["1.0"], "catalogs": [a2ui.HERMES_CATALOG_ID]},
                                      "canvas": {"versions": ["1"]}}}
LM_STUDIO = {"provider": "lmstudio", "base_url": "http://127.0.0.1:1234/v1"}
CLOUD = {"provider": "openrouter", "base_url": "https://openrouter.ai/api/v1"}
MOCK_TOOLS = {"mock_render", "mock_edit"}


@pytest.fixture(autouse=True)
def _no_config_overrides(monkeypatch):
    monkeypatch.setattr("hermes_cli.config.load_config_readonly", dict)


def _names(enabled, disabled=None) -> set:
    import model_tools
    return {tool["function"]["name"] for tool in model_tools.get_tool_definitions(
        enabled_toolsets=enabled, disabled_toolsets=disabled, quiet_mode=True, skip_tool_search_assembly=True)}


def test_a_viewer_without_ui_mock_gets_no_mock_tools_and_the_others_are_unaffected(gw):
    gw.advertise(surfaces=NO_MOCK)
    enabled, disabled = server._surface_session_toolsets("ui-1", ["file"], None, runtime=CLOUD)
    assert enabled == ["file", "ui_surfaces", "ui_canvas"]
    names = _names(enabled, disabled)
    assert {"ui_render", "canvas_edit"} <= names and not MOCK_TOOLS & names


def test_a_local_model_turn_gets_no_mock_tools_whatever_the_viewer_advertised(gw):
    gw.advertise(surfaces=MOCK)
    for selection in (["file"], None):
        enabled, disabled = server._surface_session_toolsets("ui-1", selection, None, runtime=LM_STUDIO)
        assert not MOCK_TOOLS & _names(enabled, disabled)


def test_both_present_offers_both_tools(gw):
    gw.advertise(surfaces=MOCK)
    enabled, disabled = server._surface_session_toolsets("ui-1", ["file"], None, runtime=CLOUD)
    assert enabled == ["file", "ui_surfaces", "ui_canvas", "ui_mock"]
    assert MOCK_TOOLS <= _names(enabled, disabled)
    unrestricted = server._surface_session_toolsets("ui-1", None, None, runtime=CLOUD)
    assert MOCK_TOOLS <= _names(*unrestricted)


def test_a_tool_refresh_and_a_side_agent_keep_the_build_time_decision(gw):
    built = SimpleNamespace(enabled_toolsets=["file", "ui_mock"], disabled_toolsets=None)
    assert server._carry_surface_toolset(built, ["file"], None) == (["file", "ui_mock"], None)
    assert server._without_surface_toolsets(["file", "ui_mock"], None) == (["file"], None)


def test_the_mock_tools_belong_to_one_viewer_negotiated_toolset_and_are_direct():
    from toolsets import _HERMES_CORE_TOOLS, TOOLSETS, VIEWER_NEGOTIATED_TOOLSETS
    from tools.tool_search import is_deferrable_tool_name
    assert [name for name, spec in TOOLSETS.items() if MOCK_TOOLS & set(spec["tools"])] == ["ui_mock"]
    assert "ui_mock" in VIEWER_NEGOTIATED_TOOLSETS and not MOCK_TOOLS & set(_HERMES_CORE_TOOLS)
    assert not any(is_deferrable_tool_name(name) for name in MOCK_TOOLS)


def test_a_fallback_onto_a_local_model_is_refused_at_write_and_its_row_marked_text_only(mk):
    mk.gw.sessions["ui-1"]["agent"] = SimpleNamespace(**LM_STUDIO, requested_provider="lmstudio")
    result = mk.render(render_args(case("crafted_coordinator_threads")))
    assert result["reason"] == "local_model" and result["error"] == service.LOCAL_MODEL_REFUSAL
    assert mk.gw.store.list_for("chat") == [] and not mk.gw.events("ui.surface.snapshot")
    rows = [m for m in mk.gw.db.get_messages("chat") if m.get("tool_name") == "mock_render"]
    assert (rows[-1]["display_metadata"] or {}).get("text_only") is True


def test_session_info_advertises_ui_mock_and_its_methods_are_served(gw):
    from tui_gateway.contracts.registry import EVENTS, METHODS
    assert "ui.mock" in server._session_info(None, gw.sessions["ui-1"])["capabilities"]
    for name in ("ui.mock.waive", "ui.mock.unwaive", "ui.mock.targets"):
        assert name in METHODS and name in server._methods
    assert "ui.mock.refused" in EVENTS


def test_a_delegated_child_never_gets_the_mock_tools():
    from tools.delegate_tool_toolsets import _resolve_child_toolsets
    from tools.worker_visuals import VisualTargets
    parent = SimpleNamespace(enabled_toolsets=["file", "ui_surfaces", "ui_mock"], disabled_toolsets=None)
    for grant in (None, VisualTargets(card="proof", canvas="plan")):
        enabled, disabled = _resolve_child_toolsets(parent, None, "leaf", visual_targets=grant)
        assert "ui_mock" not in enabled and not MOCK_TOOLS & _names(enabled, disabled)
