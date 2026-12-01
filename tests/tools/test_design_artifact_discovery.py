"""Open Design discovery for the "Durable documents" section under the shipped tool search, and at cold start.

Real agents built with the toolsets the gateway folds in for a surface-drawing client; the Open Design MCP
tools are registered in the real registry under their real toolset (``mcp-open-design``), so the shipped
``tools.tool_search`` default defers them behind ``tool_call`` exactly as in production.
"""

from __future__ import annotations

import json
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agent import design_artifact_readiness as readiness
from agent.system_prompt import build_system_prompt
from hermes_state import SessionDB
from tui_gateway import server
from ui_surfaces import a2ui
from ui_surfaces.guidance import (
    DESIGN_ARTIFACT_BRIDGE_NOTE, DESIGN_ARTIFACT_GUIDANCE, DESIGN_ARTIFACT_UNAVAILABLE, prompt_section,
)

OD_TOOLS = ("mcp__open_design__write_file", "mcp__open_design__create_artifact", "mcp__open_design__list_files")
A2UI = {"schema": 1, "renderers": {"a2ui": {"versions": ["1.0"], "catalogs": [a2ui.HERMES_CATALOG_ID]}}}


class _Transport:
    def write(self, frame) -> bool:
        return True


def _register_open_design():
    from tools.registry import registry
    for name in OD_TOOLS:
        registry.register(name=name, toolset="mcp-open-design", handler=lambda args, **kw: json.dumps({"ok": True}),
                          schema={"name": name, "description": f"Open Design {name.rsplit('__', 1)[-1]}.",
                                  "parameters": {"type": "object", "properties": {}}})


@pytest.fixture
def od_registry():
    from tools.registry import registry
    yield _register_open_design
    for name in OD_TOOLS:
        registry.deregister(name)


@pytest.fixture
def build(tmp_path, monkeypatch):
    """``build(toolsets)``: the agent of a session whose client draws cards (so it gets design_artifact_export)."""
    from run_agent import AIAgent
    from tools import design_artifact_od

    monkeypatch.setattr(design_artifact_od, "design_config", lambda: {"enabled": True})
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    workdir = tmp_path / "work"
    workdir.mkdir()
    monkeypatch.chdir(workdir)
    db = SessionDB(db_path=tmp_path / "state.db")

    def build(toolsets, session_id="chat"):
        db.create_session(session_id, source="desktop")
        client = _Transport()
        record = {"session_key": session_id, "history": [], "history_lock": threading.RLock(), "transport": client,
                  "agent": None, "running": False}
        monkeypatch.setattr(server, "_sessions", {"ui-1": record})
        server.dispatch({"id": 1, "method": "client.capabilities", "params": {"surfaces": A2UI}}, transport=client)
        monkeypatch.setattr(server, "_get_db", lambda: db)
        enabled, disabled = server._surface_session_toolsets("ui-1", list(toolsets), None)
        with patch("agent.process_bootstrap.OpenAI"):
            agent = AIAgent(
                api_key="test-key-1234567890", base_url="https://openrouter.ai/api/v1", model="test/model",
                quiet_mode=True, session_db=db, session_id=session_id, skip_context_files=True, skip_memory=True,
                platform="desktop", enabled_toolsets=enabled, disabled_toolsets=disabled)
        agent.client, agent.tool_delay, agent.save_trajectories = MagicMock(), 0, False
        return agent

    yield build
    db.close()


ENTITLED = ("file", "mcp-open-design")
RESTRICTED = ("file",)


# --- the gate ------------------------------------------------------------------------------------------

def test_gate_counts_deferred_open_design_tools_and_names_the_bridge():
    base = ["ui_render", "design_artifact_export", "tool_call"]
    deferred = prompt_section(base, ["mcp__open_design__write_file", "mcp__open_design__create_artifact"])
    assert DESIGN_ARTIFACT_GUIDANCE in deferred and DESIGN_ARTIFACT_BRIDGE_NOTE in deferred
    assert DESIGN_ARTIFACT_UNAVAILABLE not in deferred and "through tool_call" in deferred

    direct = prompt_section(base[:2] + ["mcp__open_design__write_file", "mcp__open_design__create_artifact"])
    assert DESIGN_ARTIFACT_GUIDANCE in direct and DESIGN_ARTIFACT_BRIDGE_NOTE not in direct

    # Half the route is not the route; an unrelated deferred tool counts for nothing.
    assert DESIGN_ARTIFACT_UNAVAILABLE in prompt_section(base, ["mcp__open_design__write_file", "web_search"])
    assert DESIGN_ARTIFACT_UNAVAILABLE in prompt_section(base, None)
    # Without the export tool there is no section at all, deferred Open Design or not.
    assert "Durable documents" not in prompt_section(["ui_render"], ["mcp__open_design__write_file",
                                                                     "mcp__open_design__create_artifact"])


def test_shipped_tool_search_default_defers_open_design_and_the_prompt_still_offers_documents(build, od_registry):
    od_registry()
    agent = build(ENTITLED)
    names = set(agent.valid_tool_names)
    assert "tool_call" in names and "design_artifact_export" in names
    assert not set(OD_TOOLS) & names  # deferred, as in production
    prompt = build_system_prompt(agent)
    assert DESIGN_ARTIFACT_GUIDANCE in prompt and DESIGN_ARTIFACT_BRIDGE_NOTE in prompt
    assert DESIGN_ARTIFACT_UNAVAILABLE not in prompt


def test_a_restricted_session_is_not_told_it_can_reach_open_design(build, od_registry):
    od_registry()
    agent = build(RESTRICTED)
    from agent.tool_executor import _tool_search_scoped_names
    assert not set(OD_TOOLS) & set(agent.valid_tool_names)
    assert not set(OD_TOOLS) & set(_tool_search_scoped_names(agent))  # the bridge refuses them too
    prompt = build_system_prompt(agent)
    assert DESIGN_ARTIFACT_UNAVAILABLE in prompt and DESIGN_ARTIFACT_BRIDGE_NOTE not in prompt
    assert not readiness.open_design_reachable(agent)


# --- cold start ----------------------------------------------------------------------------------------

@pytest.fixture
def cold_discovery(monkeypatch, od_registry):
    """Open Design is configured but still connecting; joining discovery is when its tools register."""
    joins = []
    monkeypatch.setattr(readiness, "_open_design_configured", lambda: True)
    monkeypatch.setattr(readiness, "_discovery_pending", lambda: True)

    def join(deadline):
        joins.append(deadline)
        od_registry()
    monkeypatch.setattr(readiness, "_join_discovery", join)
    return joins


def test_first_prompt_waits_for_a_cold_open_design_and_offers_documents(build, cold_discovery):
    agent = build(ENTITLED)
    assert DESIGN_ARTIFACT_UNAVAILABLE in build_system_prompt(agent)  # what the session froze before the fix
    reply = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="Hello.", tool_calls=None), finish_reason="stop")],
        model="test/model", usage=SimpleNamespace(prompt_tokens=10, completion_tokens=2, total_tokens=12))
    agent.client.chat.completions.create.side_effect = [reply]
    agent.run_conversation(user_message="Make a briefing", conversation_history=[], task_id="chat",
                           persist_user_message="Make a briefing")
    kwargs = agent.client.chat.completions.create.call_args.kwargs
    system = "\n".join(str(m["content"]) for m in kwargs["messages"] if m["role"] == "system")
    assert len(cold_discovery) == 1
    assert DESIGN_ARTIFACT_GUIDANCE in system and DESIGN_ARTIFACT_BRIDGE_NOTE in system
    assert DESIGN_ARTIFACT_UNAVAILABLE not in system
    sent = {t["function"]["name"] for t in kwargs["tools"]}
    assert "tool_call" in sent and "design_artifact_export" in sent


def test_cold_start_never_widens_a_restricted_session(build, cold_discovery):
    agent = build(RESTRICTED)
    assert readiness.await_open_design_for_first_prompt(agent) is False
    assert len(cold_discovery) == 1  # discovery ran (it serves every session) ...
    assert not set(OD_TOOLS) & set(agent.valid_tool_names)  # ... but this session gained nothing
    assert DESIGN_ARTIFACT_UNAVAILABLE in build_system_prompt(agent)


def test_no_wait_when_unneeded(build, cold_discovery, od_registry, monkeypatch):
    # A session without the export tool never waits.
    from tools import design_artifact_od
    agent = build(ENTITLED)
    monkeypatch.setattr(agent, "valid_tool_names", set(agent.valid_tool_names) - {"design_artifact_export"})
    assert readiness.await_open_design_for_first_prompt(agent) is False and cold_discovery == []
    # Nor one whose Open Design server is not configured or not due a connect.
    agent = build(ENTITLED, session_id="chat-2")
    monkeypatch.setattr(readiness, "_discovery_pending", lambda: False)
    assert readiness.await_open_design_for_first_prompt(agent) is False and cold_discovery == []
    assert design_artifact_od.design_config()["enabled"] is True


def test_already_connected_open_design_needs_no_wait(build, cold_discovery, od_registry):
    od_registry()
    agent = build(ENTITLED)
    assert readiness.await_open_design_for_first_prompt(agent) is True and cold_discovery == []


def test_server_that_never_comes_up_leaves_the_unavailable_section(build, monkeypatch):
    monkeypatch.setattr(readiness, "_open_design_configured", lambda: True)
    monkeypatch.setattr(readiness, "_discovery_pending", lambda: True)
    monkeypatch.setattr(readiness, "_join_discovery", lambda deadline: None)
    agent = build(ENTITLED)
    assert readiness.await_open_design_for_first_prompt(agent, timeout=0.01) is False
    assert DESIGN_ARTIFACT_UNAVAILABLE in build_system_prompt(agent)


# --- a session resumed while Open Design still starts (gateway restart) -------------------------------

def test_resumed_session_whose_prompt_promises_documents_waits_for_open_design(build, cold_discovery):
    assert readiness._DOCUMENTS_PROMISED in DESIGN_ARTIFACT_GUIDANCE
    assert readiness._DOCUMENTS_PROMISED not in DESIGN_ARTIFACT_UNAVAILABLE
    agent = build(ENTITLED)
    stored = "...\n" + DESIGN_ARTIFACT_GUIDANCE + "\n" + DESIGN_ARTIFACT_BRIDGE_NOTE
    assert readiness.await_open_design_for_resumed_prompt(agent, stored) is True
    assert len(cold_discovery) == 1


def test_resumed_session_that_was_never_promised_documents_does_not_wait(build, cold_discovery):
    agent = build(ENTITLED)
    assert readiness.await_open_design_for_resumed_prompt(agent, "...\n" + DESIGN_ARTIFACT_UNAVAILABLE) is False
    assert cold_discovery == []
    restricted = build(RESTRICTED, session_id="chat-r")
    assert readiness.await_open_design_for_resumed_prompt(restricted, DESIGN_ARTIFACT_GUIDANCE) is False
    assert not set(OD_TOOLS) & set(restricted.valid_tool_names)
