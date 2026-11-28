"""Only a tui_gateway session with a viewer that can draw gets the surface tools and their prompt section
(docs/ui-surfaces.md section 1). Every other way an agent is built gets neither: an unrestricted toolset
selection (the CLI), ``all``, a delegated child, a background side agent, a tool refresh, a rebuilt session."""

from types import SimpleNamespace

import pytest

from tests.tui_gateway import test_ui_canvas as canvas_tests
from tui_gateway import server
from ui_surfaces.guidance import prompt_section

gw = canvas_tests.gw  # the fixture of the canvas tests
SURFACE_TOOLS = {"ui_render", "ui_ask", "canvas_edit"}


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


def test_an_unrestricted_selection_stays_unrestricted_and_without_them_even_with_a_viewer(gw):
    """The gateway's selection is ``None`` only when no toolsets are configured at all. That cannot be
    spelled as a list without changing what else the agent gets, so such a session has no surface tools."""
    gw.advertise()
    enabled, disabled = server._surface_session_toolsets("ui-1", None, None)
    assert enabled is None and not (SURFACE_TOOLS & _names(enabled, disabled))


def test_a_session_with_no_viewer_gets_neither_whatever_its_selection_names(gw):
    """A new, resumed or rebuilt session is decided the same way: by the viewers attached when its agent is built."""
    for selection in (None, ["file"], ["file", "ui_surfaces", "ui_canvas"], ["all"]):
        enabled, disabled = server._surface_session_toolsets("ui-1", selection, None)
        assert not (SURFACE_TOOLS & _names(enabled, disabled)), selection
        assert "ui_surfaces" not in (enabled or []) and "ui_canvas" not in (enabled or [])


def test_a_delegated_child_never_inherits_them(gw):
    from tools.delegate_tool_toolsets import DELEGATE_BLOCKED_TOOLS, _resolve_child_toolsets
    assert SURFACE_TOOLS <= DELEGATE_BLOCKED_TOOLS
    parent = SimpleNamespace(enabled_toolsets=["file", "terminal", "ui_surfaces", "ui_canvas"], disabled_toolsets=None,
                             valid_tool_names={"read_file", "terminal", *SURFACE_TOOLS})
    for asked in (None, ["file", "ui_surfaces", "ui_canvas"]):
        enabled, disabled = _resolve_child_toolsets(parent, asked, "leaf")
        assert "ui_surfaces" not in enabled and "ui_canvas" not in enabled
        assert {"ui_surfaces", "ui_canvas"} <= set(disabled)  # and subtracted after any composite expands
        assert not (SURFACE_TOOLS & _names(enabled, disabled))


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


def test_a_refresh_of_an_unrestricted_agent_does_not_add_them(gw):
    gw.advertise()
    agent = SimpleNamespace(enabled_toolsets=None, disabled_toolsets=None)
    enabled, disabled = server._carry_surface_toolset(agent, None, None)
    assert enabled is None and not (SURFACE_TOOLS & _names(enabled, disabled))
