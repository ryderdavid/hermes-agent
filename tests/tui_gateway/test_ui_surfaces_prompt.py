"""The system-prompt section for cards, forms and the canvas is there exactly when the session's agent
has the tools, which is exactly when a client attached to the session said it draws them.

Real agents, built with the toolsets the gateway folds in for what the connection advertised; the
prompt is the one the agent sends.
"""

import threading
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agent.system_prompt import build_system_prompt
from hermes_state import SessionDB
from tui_gateway import server
from ui_surfaces import a2ui
from ui_surfaces.guidance import (
    CANVAS_GUIDANCE, DIRECT_JSON_GUIDANCE, EXPRESS_GUIDANCE, HONEST_NUMBERS_GUIDANCE, REPLY_FORM_GUIDANCE,
    SURFACES_GUIDANCE, diagram_guidance, escalation_guidance, prompt_section,
)

A2UI = {"schema": 1, "renderers": {"a2ui": {"versions": ["1.0"], "catalogs": [a2ui.HERMES_CATALOG_ID]}}}
BOTH = {"schema": 1, "renderers": {**A2UI["renderers"], "canvas": {"versions": ["1"]}}}


class _Transport:
    def write(self, frame) -> bool:
        return True


@pytest.fixture
def build(tmp_path, monkeypatch):
    """``build(surfaces, provider=None)``: the agent of a session whose one client advertised *surfaces*
    (``None``: none), running on *provider*."""
    from run_agent import AIAgent

    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    # Not in this checkout: the prompt quotes the working directory's recent commit subjects.
    workdir = tmp_path / "work"
    workdir.mkdir()
    monkeypatch.chdir(workdir)
    db = SessionDB(db_path=tmp_path / "state.db")
    db.create_session("chat", source="desktop")
    monkeypatch.setattr(server, "_get_db", lambda: db)

    def build(surfaces, provider=None):
        client = _Transport()
        record = {"session_key": "chat", "history": [], "history_lock": threading.RLock(), "transport": client,
                  "agent": None, "running": False}
        monkeypatch.setattr(server, "_sessions", {"ui-1": record})
        if surfaces is not None:
            server.dispatch({"id": 1, "method": "client.capabilities", "params": {"surfaces": surfaces}},
                            transport=client)
        enabled, disabled = server._surface_session_toolsets("ui-1", ["file", "delegation"], None)
        with patch("agent.process_bootstrap.OpenAI"):
            agent = AIAgent(
                api_key="test-key-1234567890", base_url="https://openrouter.ai/api/v1", model="test/model",
                provider=provider,
                quiet_mode=True, session_db=db, session_id="chat", skip_context_files=True, skip_memory=True,
                platform="desktop", enabled_toolsets=enabled, disabled_toolsets=disabled)
        agent.client, agent.tool_delay, agent.save_trajectories = MagicMock(), 0, False
        return agent

    yield build
    db.close()


def test_a_session_without_a_surface_client_gets_neither_the_tools_nor_a_word_about_them(build):
    agent = build(None)
    prompt = build_system_prompt(agent)

    assert {"ui_render", "ui_ask", "canvas_edit"}.isdisjoint(agent.valid_tool_names)
    assert SURFACES_GUIDANCE not in prompt and CANVAS_GUIDANCE not in prompt
    for word in ("ui_render", "ui_ask", "canvas_edit", "[surface action]", "## Cards and forms", "## The shared canvas"):
        assert word not in prompt, word


def test_a_client_that_draws_cards_gets_the_card_section_and_not_the_canvas_one(build):
    agent = build(A2UI)
    prompt = build_system_prompt(agent)

    assert {"ui_render", "ui_ask"} <= set(agent.valid_tool_names) and "canvas_edit" not in agent.valid_tool_names
    assert prompt.count(SURFACES_GUIDANCE) == 1 and CANVAS_GUIDANCE not in prompt and "canvas_edit" not in prompt


def test_a_client_that_also_draws_the_canvas_gets_both_sections_once_and_the_model_is_sent_them(build):
    agent = build(BOTH)
    prompt = build_system_prompt(agent)

    assert {"ui_render", "ui_ask", "canvas_edit"} <= set(agent.valid_tool_names)
    assert prompt.count(SURFACES_GUIDANCE) == 1 and prompt.count(CANVAS_GUIDANCE) == 1
    assert prompt.index(SURFACES_GUIDANCE) < prompt.index(CANVAS_GUIDANCE)
    assert build_system_prompt(agent) == prompt  # the same bytes on a rebuild: nothing in it moves

    reply = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="Hello.", tool_calls=None), finish_reason="stop")],
        model="test/model", usage=SimpleNamespace(prompt_tokens=10, completion_tokens=2, total_tokens=12))
    agent.client.chat.completions.create.side_effect = [reply]
    agent.run_conversation(user_message="Hi", conversation_history=[], task_id="chat", persist_user_message="Hi")
    sent = agent.client.chat.completions.create.call_args.kwargs["messages"]
    system = "\n".join(str(m["content"]) for m in sent if m["role"] == "system")
    assert SURFACES_GUIDANCE in system and CANVAS_GUIDANCE in system


def test_the_sections_say_what_they_must_and_stay_short():
    assert prompt_section(None) == prompt_section(["terminal", "read_file"]) == ""
    cards = f"{SURFACES_GUIDANCE}\n\n{DIRECT_JSON_GUIDANCE}\n\n{REPLY_FORM_GUIDANCE}"
    honesty = f"\n\n{HONEST_NUMBERS_GUIDANCE}\n\n"
    assert prompt_section(["ui_render"]) == (
        f"{cards}\n\n{escalation_guidance({'ui_render'})}{honesty}{diagram_guidance({'ui_render'})}")
    assert prompt_section(["canvas_edit"]) == CANVAS_GUIDANCE
    both = {'ui_render', 'canvas_edit'}
    assert prompt_section(["canvas_edit", "ui_ask", "ui_render"]) == (
        f"{cards}\n\n{escalation_guidance(both)}{honesty}{diagram_guidance(both)}\n\n{CANVAS_GUIDANCE}")
    assert len(SURFACES_GUIDANCE.encode("utf-8")) < 1536 and len(CANVAS_GUIDANCE.encode("utf-8")) < 1024

    for phrase in ("Text stays the default", "at least one sentence of text", "ui_render draws a card and returns",
                   "only when you cannot continue without the answer", "Reuse a card's name",
                   "Always give fallback_text", '"[surface action]"', "untrusted input",
                   "never authorise a risky or irreversible step", "coordinator mode", "delegate_task"):
        assert phrase in SURFACES_GUIDANCE, phrase
    for phrase in ("stable id", "base_revision", "stale_revision", "retry with the current revision",
                   "Never write status into a label", "never starts, stops or changes", "ask_about",
                   "start_thread", "now with a default task; ask nothing first", '"[canvas selection]"'):
        assert phrase in CANVAS_GUIDANCE, phrase
    # The component reference is not repeated here: it lives in the tool description and the catalog.
    assert "Metric(" not in SURFACES_GUIDANCE and "Chart" not in SURFACES_GUIDANCE
    from ui_surfaces.actions import follow_up_text
    from ui_surfaces.envelope import Surface
    surface = Surface("s_aaaaaaaaaaaa", "chat", "card", "a2ui", "1.0", None, 1, "T", "F", "ready", ("go",), {}, "", "")
    assert follow_up_text(surface, "go", {}).startswith("[surface action]")  # the label the section names


def test_the_card_section_asks_the_agents_provider_for_its_payload_form(build, tmp_path, monkeypatch):
    """openspec surface-guardrails-and-baseline 3.3: an unmeasured provider is asked for Direct JSON; one the
    config table sets to Express is asked for Express."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    agent = build(A2UI, provider="openrouter")
    assert agent.provider == "openrouter"
    prompt = build_system_prompt(agent)
    assert prompt.count(DIRECT_JSON_GUIDANCE) == 1 and EXPRESS_GUIDANCE not in prompt

    import yaml
    (home / "config.yaml").write_text(yaml.safe_dump(
        {"ui_surfaces": {"payload_forms": {"openrouter": "express"}}}), encoding="utf-8")
    prompt = build_system_prompt(build(A2UI, provider="openrouter"))
    assert prompt.count(EXPRESS_GUIDANCE) == 1 and DIRECT_JSON_GUIDANCE not in prompt


def test_codex_is_asked_for_express_by_default_and_the_config_still_wins(build, tmp_path, monkeypatch):
    """hermes-agent-dc5.37: Codex writes Express unless the config table pins it to Direct JSON."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    agent = build(A2UI, provider="openai-codex")
    assert agent.provider == "openai-codex"
    prompt = build_system_prompt(agent)
    assert prompt.count(EXPRESS_GUIDANCE) == 1 and DIRECT_JSON_GUIDANCE not in prompt

    import yaml
    (home / "config.yaml").write_text(yaml.safe_dump(
        {"ui_surfaces": {"payload_forms": {"openai-codex": "direct_json"}}}), encoding="utf-8")
    prompt = build_system_prompt(build(A2UI, provider="openai-codex"))
    assert prompt.count(DIRECT_JSON_GUIDANCE) == 1 and EXPRESS_GUIDANCE not in prompt
