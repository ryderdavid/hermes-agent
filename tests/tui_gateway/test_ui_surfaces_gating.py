"""Only a tui_gateway session with a viewer that can draw gets the surface tools and their prompt section
(docs/ui-surfaces.md section 1), whether its toolset selection is named or unrestricted. Every other way an
agent is built gets neither: no viewer, an unrestricted selection elsewhere (the CLI), ``all``, a delegated
child, a background side agent, a tool refresh, a rebuilt session."""

from types import SimpleNamespace

import pytest

from tests.tui_gateway import test_ui_canvas as canvas_tests
from tui_gateway import server
from ui_surfaces.guidance import prompt_section

gw = canvas_tests.gw  # the fixture of the canvas tests
SURFACE_TOOLS = {"ui_render", "ui_ask", "canvas_edit", "design_artifact_export"}


@pytest.fixture(autouse=True)
def _design_artifacts_opted_in(monkeypatch):
    """A profile that opted in (design_artifacts.enabled): the export tool then follows the same viewer
    negotiation as the card tools, so every assertion below covers it too."""
    from tools import design_artifact_od
    from tools.registry import invalidate_check_fn_cache
    monkeypatch.setattr(design_artifact_od, "design_config", lambda: {"enabled": True})
    invalidate_check_fn_cache()
    yield
    invalidate_check_fn_cache()


def _names(enabled, disabled=None) -> set:
    import model_tools
    return {tool["function"]["name"] for tool in model_tools.get_tool_definitions(
        enabled_toolsets=enabled, disabled_toolsets=disabled, quiet_mode=True, skip_tool_search_assembly=True)}


def test_no_restriction_does_not_mean_the_surface_tools():
    """``enabled_toolsets=None`` is what the CLI and any caller with no selection passes."""
    unrestricted = _names(None)
    assert "terminal" in unrestricted and not (SURFACE_TOOLS & unrestricted)
    assert prompt_section(unrestricted) == ""  # so no prompt section either


def test_the_all_toolset_does_not_span_them():
    from toolsets import resolve_toolset
    assert not (SURFACE_TOOLS & set(resolve_toolset("all"))) and not (SURFACE_TOOLS & _names(["all"]))


def test_a_session_whose_viewer_draws_gets_them_added_to_its_named_selection(gw):
    gw.advertise()
    enabled, disabled = server._surface_session_toolsets("ui-1", ["file", "terminal"], None)
    assert enabled == ["file", "terminal", "ui_surfaces", "ui_canvas"] and not disabled
    assert _names(enabled, disabled) == _names(["file", "terminal"]) | SURFACE_TOOLS
    assert "## Cards and forms in the chat" in prompt_section(_names(enabled, disabled))


def test_an_unrestricted_session_whose_viewer_draws_gets_them_and_keeps_every_other_tool(gw):
    """``None`` is the usual chat (no toolsets configured). It is spelled out by name with the two toolsets
    added, so the agent has exactly what no restriction gives it, plus the surface tools."""
    from toolsets import spelled_unrestricted
    gw.advertise()
    enabled, disabled = server._surface_session_toolsets("ui-1", None, None)
    assert enabled == [*spelled_unrestricted(), "ui_surfaces", "ui_canvas"] and not disabled
    assert _names(enabled, disabled) == _names(None) | SURFACE_TOOLS
    assert "context_engine" in enabled and "memory" in enabled  # the gates that read names, as they read None
    assert "kanban" not in enabled  # naming it would opt the chat into the kanban workflow, which None does not


@pytest.mark.parametrize("selection", [None, ["file", "terminal"]])
def test_a_viewer_that_draws_cards_but_no_canvas_gets_no_canvas_tool(gw, selection):
    gw.advertise(surfaces=canvas_tests.A2UI_ONLY)
    enabled, disabled = server._surface_session_toolsets("ui-1", selection, None)
    assert _names(enabled, disabled) == _names(selection) | {"ui_render", "ui_ask", "design_artifact_export"}


@pytest.mark.parametrize("selection", [None, ["file", "terminal"]])
def test_a_session_with_no_viewer_keeps_its_selection_without_them(gw, selection):
    enabled, disabled = server._surface_session_toolsets("ui-1", selection, None)
    assert enabled == selection  # an unrestricted selection stays unrestricted
    assert _names(enabled, disabled) == _names(selection) and not (SURFACE_TOOLS & _names(enabled, disabled))


def test_a_session_with_no_viewer_gets_neither_whatever_its_selection_names(gw):
    """A new, resumed or rebuilt session is decided the same way: by the viewers attached when its agent is built."""
    for selection in (None, ["file"], ["file", "ui_surfaces", "ui_canvas"], ["all"]):
        enabled, disabled = server._surface_session_toolsets("ui-1", selection, None)
        assert not (SURFACE_TOOLS & _names(enabled, disabled)), selection
        assert "ui_surfaces" not in (enabled or []) and "ui_canvas" not in (enabled or [])


def test_a_delegated_child_needs_an_explicit_visual_target(gw):
    from tools.delegate_tool_toolsets import _resolve_child_toolsets
    from tools.worker_visuals import VisualTargets
    parent = SimpleNamespace(enabled_toolsets=["file", "terminal", "ui_surfaces", "ui_canvas"], disabled_toolsets=None,
                             valid_tool_names={"read_file", "terminal", *SURFACE_TOOLS})
    for asked in (None, ["file", "ui_surfaces", "ui_canvas"]):
        enabled, disabled = _resolve_child_toolsets(parent, asked, "leaf")
        assert "ui_surfaces" not in enabled and "ui_canvas" not in enabled
        assert {"ui_surfaces", "ui_canvas"} <= set(disabled)  # and subtracted after any composite expands
        assert not (SURFACE_TOOLS & _names(enabled, disabled))
    grant = VisualTargets(card="proof", canvas="plan", project_id="project", artifact_id="preview")
    enabled, disabled = _resolve_child_toolsets(parent, None, "leaf", visual_targets=grant)
    assert _names(enabled, disabled) == _names(["file", "terminal"]) | (SURFACE_TOOLS - {"ui_ask"})
    enabled, disabled = _resolve_child_toolsets(parent, None, "leaf", visual_targets=VisualTargets(card="proof"))
    assert SURFACE_TOOLS & _names(enabled, disabled) == {"ui_render"}


@pytest.mark.parametrize("route, offered", [
    ({}, True),  # inherits the parent's cloud route
    ({"override_provider": "custom", "override_base_url": "http://127.0.0.1:1234/v1"}, False),  # LM Studio
    ({"override_provider": "custom", "override_base_url": "http://studio.tail1234.ts.net:11434/v1"}, False),
])
def test_a_worker_on_a_local_model_is_not_offered_them_whatever_its_parent_grants(gw, monkeypatch, route, offered):
    """surface-guardrails-and-baseline GB-D3 at build: the grant is dropped with the tools, the mock tools never."""
    import socket
    import threading
    from unittest.mock import MagicMock, patch
    from tools.delegate_tool import _build_child_agent
    from tools.worker_visuals import VisualTargets

    def _no_network(*_args, **_kwargs):
        raise AssertionError("no network in this test")
    monkeypatch.setattr(socket.socket, "connect", _no_network)
    parent = MagicMock(base_url="https://openrouter.ai/api/v1", api_key="***", provider="openrouter",
                       requested_provider="openrouter", api_mode="chat_completions", model="anthropic/claude-sonnet-4",
                       enabled_toolsets=["file", "terminal", "ui_surfaces", "ui_canvas", "ui_mock"],
                       disabled_toolsets=None, providers_allowed=None, providers_ignored=None, providers_order=None,
                       provider_sort=None, _session_db=None, _delegate_depth=0, _active_children=[],
                       _active_children_lock=threading.Lock(), _print_fn=None, tool_progress_callback=None)
    grant = VisualTargets(card="proof", canvas="plan", project_id="project", artifact_id="preview")
    with patch("run_agent.AIAgent") as built:
        child = _build_child_agent(task_index=0, goal="Draw a preview", context=None, toolsets=None, model=None,
                                   max_iterations=5, task_count=1, parent_agent=parent, visual_targets=grant, **route)
    kwargs = built.call_args.kwargs
    names = _names(kwargs["enabled_toolsets"], kwargs["disabled_toolsets"])
    assert not {"mock_render", "mock_edit"} & names and "ui_mock" not in kwargs["enabled_toolsets"]
    if offered:
        assert SURFACE_TOOLS & names == SURFACE_TOOLS - {"ui_ask"} and child._visual_targets is grant
    else:
        assert not SURFACE_TOOLS & names and child._visual_targets is None


def test_a_child_of_an_unrestricted_session_with_a_viewer_never_inherits_them(gw):
    from tools.delegate_tool_toolsets import DELEGATE_BLOCKED_TOOLS, _resolve_child_toolsets
    gw.advertise()
    built, _ = server._surface_session_toolsets("ui-1", None, None)
    parent = SimpleNamespace(enabled_toolsets=built, disabled_toolsets=None, valid_tool_names=_names(built))
    enabled, disabled = _resolve_child_toolsets(parent, None, "leaf")
    assert "terminal" in _names(enabled, disabled)
    assert not ((DELEGATE_BLOCKED_TOOLS | SURFACE_TOOLS) & _names(enabled, disabled))


def test_a_background_side_agent_never_copies_them_from_its_parent(gw, monkeypatch):
    monkeypatch.setattr(server, "_load_cfg", dict)
    monkeypatch.setattr(server, "_load_reasoning_config", lambda *a, **kw: None)
    monkeypatch.setattr(server, "_load_service_tier", lambda *a, **kw: None)
    parent = SimpleNamespace(model="test/model", enabled_toolsets=["file", "ui_surfaces", "ui_canvas"],
                             disabled_toolsets=["web"], _fallback_chain=[], _session_db=gw.db)

    kwargs = server._background_agent_kwargs(parent, "bg_1")

    assert kwargs["enabled_toolsets"] == ["file"]
    assert kwargs["disabled_toolsets"] == ["web"]  # a named selection simply loses them
    assert not (SURFACE_TOOLS & _names(kwargs["enabled_toolsets"], kwargs["disabled_toolsets"]))
    unrestricted = SimpleNamespace(model="test/model", enabled_toolsets=None, disabled_toolsets=None, _fallback_chain=[],
                                   _session_db=gw.db)
    monkeypatch.setattr(server, "_load_enabled_toolsets", lambda platform=None: None)
    monkeypatch.setattr(server, "_load_disabled_toolsets", lambda: None)
    kwargs = server._background_agent_kwargs(unrestricted, "bg_2")
    assert not (SURFACE_TOOLS & _names(kwargs["enabled_toolsets"], kwargs["disabled_toolsets"]))
    # The parent of the usual chat: unrestricted, built for a viewer that draws.
    gw.advertise()
    unrestricted.enabled_toolsets, _ = server._surface_session_toolsets("ui-1", None, None)
    kwargs = server._background_agent_kwargs(unrestricted, "bg_3")
    assert _names(kwargs["enabled_toolsets"], kwargs["disabled_toolsets"]) == _names(None)


@pytest.mark.parametrize("built, expected", [
    (["file", "ui_surfaces", "ui_canvas"], (["file", "web", "ui_surfaces", "ui_canvas"], None)),
    (["file", "ui_surfaces"], (["file", "web", "ui_surfaces"], None)),
    (["file"], (["file", "web"], None)),
])
def test_a_tool_refresh_keeps_what_the_agent_was_built_with(gw, built, expected):
    """An MCP reload (and anything else that rebuilds a live agent's tool list) neither adds the tools for a
    viewer that attached later nor drops them."""
    gw.advertise()
    agent = SimpleNamespace(enabled_toolsets=built, disabled_toolsets=None)
    assert server._carry_surface_toolset(agent, ["file", "web", "ui_surfaces", "ui_canvas"], None) == expected


def test_a_refresh_of_an_unrestricted_agent_keeps_what_it_was_built_with(gw):
    """The refresh loads ``None`` again: an agent built without a viewer stays without, whoever attached
    since; one built with a viewer keeps them, whoever left."""
    gw.advertise()
    agent = SimpleNamespace(enabled_toolsets=None, disabled_toolsets=None)
    enabled, disabled = server._carry_surface_toolset(agent, None, None)
    assert enabled is None and _names(enabled, disabled) == _names(None)
    agent.enabled_toolsets, _ = server._surface_session_toolsets("ui-1", None, None)
    gw.advertise(surfaces=None)  # the viewer withdraws
    enabled, disabled = server._carry_surface_toolset(agent, None, None)
    assert _names(enabled, disabled) == _names(None) | SURFACE_TOOLS


def test_a_drawing_viewer_without_the_opt_in_gets_no_export_tool(gw, monkeypatch):
    from tools import design_artifact_od
    from tools.registry import invalidate_check_fn_cache
    monkeypatch.setattr(design_artifact_od, "design_config", dict)
    invalidate_check_fn_cache()
    gw.advertise(surfaces=canvas_tests.A2UI_ONLY)
    enabled, disabled = server._surface_session_toolsets("ui-1", ["file", "terminal"], None)
    names = _names(enabled, disabled)
    assert {"ui_render", "ui_ask"} <= names and "design_artifact_export" not in names
    assert "Durable documents" not in prompt_section(names)
