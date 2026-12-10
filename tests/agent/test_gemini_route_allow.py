"""GR13a: where the metered Gemini API (route B) may run — chats (on by default), delegated tasks
(off) and background tasks (off) — and that automatic selection never picks it.

One test per scenario of "The owner chooses where the Gemini API may be used" in
openspec/changes/gemini-chat-routes/specs/gemini-api-route/spec.md, plus the chat switch and the
safety net in the metered client. No real Gemini or 1Password call: fixtures come from
tests/agent/test_gemini_route.py (fake Connect on 127.0.0.1, MockTransport for Google, sockets fenced).
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from agent import gemini_route
from agent.gemini_route import GeminiRouteUnavailable
from tests.agent.test_gemini_route import (  # fixtures are used by name
    FakeGemini, _ask, connect, isolated_home, no_network,
)

DELEGATION_REFUSED = "The Gemini API is not allowed for delegated tasks (Settings → Model → Gemini)"
BACKGROUND_REFUSED = "The Gemini API is not allowed for background tasks (Settings → Model → Gemini)"
CHAT_REFUSED = "The Gemini API is not allowed for chats (Settings → Model → Gemini)"


@pytest.fixture
def config(monkeypatch):
    """The effective config route B reads; ``model`` is the profile's main model (delegation default)."""
    holder = {"cfg": {}}

    def set_cfg(model=None, **gemini):
        holder["cfg"] = {"providers": {"gemini": {"enabled": True, **gemini}}, **({"model": model} if model else {})}

    monkeypatch.setattr(gemini_route, "_load_config", lambda: holder["cfg"])
    monkeypatch.setattr(gemini_route, "key_state", lambda: "works")
    return set_cfg


def _ledger_calls() -> int:
    from agent.gemini_ledger import month_totals
    return month_totals()["calls"]


def test_the_switches_default_to_chats_only(config):
    config()
    assert gemini_route.settings()["allow"] == {"chat": True, "delegation": False, "background": False}
    assert gemini_route.unavailable_reason(use="chat") is None
    assert gemini_route.unavailable_reason(use="delegation") == DELEGATION_REFUSED
    assert gemini_route.unavailable_reason(use="background") == BACKGROUND_REFUSED


# ── Scenario: Delegation not allowed ──────────────────────────────────────────────────────────

def test_a_thread_of_a_gemini_chat_runs_on_the_delegation_default(config, monkeypatch):
    config(model={"provider": "deepseek", "default": "deepseek-v4-pro"})
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-deepseek-key")
    from tools.delegate_tool_config import _resolve_child_runtime, _resolve_delegation_credentials
    parent = SimpleNamespace(provider="gemini", model="gemini-4-neon", base_url="https://generativelanguage.googleapis.com/v1beta",
                             api_mode="chat_completions", request_overrides={}, requested_provider="gemini")
    creds = _resolve_delegation_credentials({}, parent)  # the task names no model
    assert creds["provider"] == "deepseek" and creds["model"] == "deepseek-v4-pro"
    assert creds["api_key"] == "test-deepseek-key"
    runtime = _resolve_child_runtime(
        parent, {}, gemini_route.ROUTE_KEY_PLACEHOLDER, model=creds["model"], override_provider=creds["provider"],
        override_base_url=creds["base_url"], override_api_key=creds["api_key"], override_api_mode=creds["api_mode"],
        override_acp_command=None, override_acp_args=None)
    assert runtime["provider"] == "deepseek" and runtime["model"] == "deepseek-v4-pro"
    assert runtime["api_key"] == "test-deepseek-key"
    assert _ledger_calls() == 0


def test_a_thread_of_a_gemini_chat_with_no_default_is_refused_with_the_switch(config):
    config(model={"provider": "gemini", "default": "gemini-4-neon"})  # the main model is route B too
    from tools.delegate_tool_config import _resolve_delegation_credentials
    with pytest.raises(ValueError, match=r"not allowed for delegated tasks \(Settings → Model → Gemini\); set a delegation model"):
        _resolve_delegation_credentials({}, SimpleNamespace(provider="gemini", request_overrides={}))


def test_delegation_allowed_lets_a_thread_inherit_the_gemini_model(config):
    config(allow={"delegation": True})
    from tools.delegate_tool_config import _resolve_delegation_credentials
    creds = _resolve_delegation_credentials({}, SimpleNamespace(provider="gemini", request_overrides={}))
    assert creds["provider"] is None  # pure inherit, as before GR13a
    creds = _resolve_delegation_credentials({"provider": "gemini", "model": "gemini-4-neon"}, SimpleNamespace(provider="x"))
    assert creds["provider"] == "gemini" and creds["api_key"] == gemini_route.ROUTE_KEY_PLACEHOLDER


def test_a_delegated_agent_on_gemini_is_refused_at_its_turn_and_in_its_client(config, connect):
    config()
    child = SimpleNamespace(provider="gemini", _delegate_depth=1, _emit_warning=lambda m: None)
    assert gemini_route.turn_gate(child) == DELEGATION_REFUSED
    from agent.gemini_metered_client import agent_context
    google = FakeGemini(connect)
    with pytest.raises(GeminiRouteUnavailable, match="delegated tasks"):
        _ask(google.client(context=agent_context(child)))
    assert google.requests == [] and _ledger_calls() == 0


# ── Scenario: Delegation asks for a Gemini API model while not allowed ────────────────────────

@pytest.mark.parametrize("route", [
    {"provider": "gemini", "model": "gemini-4-neon"},
    {"provider": "google", "model": "gemini-4-neon"},
    {"model": "gemini-4-neon"},  # the model on the parent's (Gemini API) route
])
def test_a_delegated_task_asking_for_gemini_is_refused(config, route):
    config()
    from tools.delegate_tool_config import _resolve_delegation_credentials
    with pytest.raises(ValueError) as refused:
        _resolve_delegation_credentials(route, SimpleNamespace(provider="gemini", request_overrides={}))
    assert str(refused.value) == DELEGATION_REFUSED


def test_a_worker_route_on_gemini_is_refused(config):
    config()
    from hermes_cli import kanban_epic_routes
    with pytest.raises(GeminiRouteUnavailable, match="delegated tasks"):
        kanban_epic_routes._resolve_runtime("gemini", "gemini-4-neon")
    with pytest.raises(GeminiRouteUnavailable, match="delegated tasks"):
        kanban_epic_routes._resolve_credentials("gemini", "gemini-4-neon")


# ── Scenario: Background task ─────────────────────────────────────────────────────────────────

def test_a_title_model_on_gemini_falls_to_the_next_auxiliary_candidate(config, isolated_home, monkeypatch, connect):
    config()
    # The next auxiliary candidate is the task's declared fallback (with a main provider selected, Hermes
    # never guesses another logged-in provider).
    (isolated_home / "config.yaml").write_text(
        "auxiliary:\n  title_generation:\n    provider: gemini\n    model: gemini-4-neon\n"
        "    fallback_chain:\n      - provider: deepseek\n        model: deepseek-v4-pro\n", encoding="utf-8")
    from hermes_cli import config as config_module
    config_module._LOAD_CONFIG_CACHE.clear()
    config_module._RAW_CONFIG_CACHE.clear()
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-deepseek-key")
    from agent import auxiliary_client
    from agent.gemini_metered_client import MeteredGeminiClient
    # The explicit provider is refused (naming the switch) ...
    assert auxiliary_client.resolve_provider_client("gemini", model="gemini-4-neon") == (None, None)
    # ... and "auto" trying a Gemini API main model first falls through to the next candidate.
    main = {"provider": "gemini", "model": "gemini-4-neon", "base_url": "https://generativelanguage.googleapis.com/v1beta",
            "api_key": gemini_route.ROUTE_KEY_PLACEHOLDER, "api_mode": "chat_completions"}
    provider, model, base_url, api_key, api_mode = auxiliary_client._resolve_task_provider_model("title_generation")
    assert (provider, model) == ("auto", None)
    client, final_model, _resolved, _effective = auxiliary_client._resolve_call_client(  # call_llm's resolution
        "title_generation", provider=None, model=None, base_url=None, api_key=None, resolved_provider=provider,
        resolved_model=model, resolved_base_url=base_url, resolved_api_key=api_key, resolved_api_mode=api_mode,
        main_runtime=main, async_mode=False)
    assert client is not None and not isinstance(client, MeteredGeminiClient)
    assert final_model == "deepseek-v4-pro"
    assert _ledger_calls() == 0


def test_an_auxiliary_call_on_the_metered_client_is_refused_while_background_is_off(config, connect):
    config()
    google = FakeGemini(connect)
    with pytest.raises(GeminiRouteUnavailable, match="background tasks"):
        _ask(google.client(context=lambda: ("s", "auxiliary")))
    assert google.requests == [] and _ledger_calls() == 0


def test_a_background_review_fork_on_gemini_never_calls_the_route(config):
    config()
    fork = SimpleNamespace(provider="gemini", _gemini_route_use="background", _delegate_depth=0)
    assert gemini_route.agent_use(fork) == "background"
    assert gemini_route.turn_gate(fork) == BACKGROUND_REFUSED


def test_background_allowed_lets_an_explicit_title_model_use_the_route(config, connect):
    config(allow={"background": True})
    from agent import auxiliary_client
    from agent.gemini_metered_client import MeteredGeminiClient
    client, _model = auxiliary_client.resolve_provider_client("gemini", model="gemini-4-neon")
    assert isinstance(client, MeteredGeminiClient)


# ── Scenario: Never chosen automatically ──────────────────────────────────────────────────────

def test_automatic_selection_picks_the_other_provider_never_the_gemini_api(config, monkeypatch):
    config(allow={"chat": True, "delegation": True, "background": True})  # every switch on, key works
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaEnvironmentKeyThatMustNotBeUsed000000")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-deepseek-key")
    from hermes_cli.auth import resolve_provider
    from hermes_cli.runtime_provider import resolve_runtime_provider
    assert resolve_provider("auto") == "deepseek"
    assert resolve_runtime_provider(requested=None)["provider"] == "deepseek"
    from agent import auxiliary_client
    from agent.gemini_metered_client import MeteredGeminiClient
    client, _model = auxiliary_client._resolve_api_key_provider()
    assert not isinstance(client, MeteredGeminiClient)


# ── the chat switch ───────────────────────────────────────────────────────────────────────────

def test_chats_off_refuses_selection_the_picker_and_the_turn(config):
    config(allow={"chat": False})
    from hermes_cli.runtime_provider import resolve_runtime_provider
    with pytest.raises(GeminiRouteUnavailable, match="not allowed for chats"):
        resolve_runtime_provider(requested="gemini", target_model="gemini-4-neon")
    row = gemini_route.picker_row()
    assert row["available"] is False and row["unavailable_reason"] == CHAT_REFUSED
    chat = SimpleNamespace(provider="gemini", _delegate_depth=0, _emit_warning=lambda m: None)
    assert gemini_route.turn_gate(chat) == CHAT_REFUSED


# ── GR16: threads of a Gemini API chat run on the delegation route ────────────────────────────

GOOGLE = "https://generativelanguage.googleapis.com/v1beta"


def _delegate_from_gemini_chat(delegation_cfg):
    """Real ``delegate_task`` from a coordinator on route B, one task naming no route. Real route and
    credential resolution; the child's construction is recorded and its run is not started.
    Returns ``(tool result, AIAgent kwargs of the one child)``."""
    import json
    from unittest.mock import MagicMock, patch

    from tests.tools.test_delegation_route_fields import _construct, _parent
    parent = _parent()
    parent.provider, parent.model, parent.base_url = "gemini", "gemini-4-neon", GOOGLE
    parent.api_key, parent.requested_provider = gemini_route.ROUTE_KEY_PLACEHOLDER, "gemini"
    batches = []
    with (
        patch("tools.delegate_tool._load_config", return_value=delegation_cfg),
        patch("tools.delegate_tool_config._load_config", return_value=delegation_cfg),
        patch("run_agent.AIAgent", side_effect=_construct) as agent,
        patch("tools.delegate_tool._run_batch",
              side_effect=lambda batch, background: batches.append(batch) or json.dumps({"status": "built"})),
    ):
        from tools.delegate_tool import delegate_task
        result = json.loads(delegate_task(tasks=[{"goal": "Implement the parser"}], parent_agent=parent))
    assert isinstance(agent, MagicMock) and len(agent.call_args_list) == 1, result
    return result, agent.call_args_list[0].kwargs


def _child_client(kwargs):
    """The client the child agent would build for its route (the one that writes ledger rows on route B)."""
    from agent.agent_runtime_helpers import create_openai_client
    child = SimpleNamespace(provider=kwargs.get("provider"), model=kwargs.get("model"), session_id="thread-1",
                            _delegate_depth=1, _client_log_context=lambda: "test",
                            _build_keepalive_http_client=lambda *a, **k: None)
    return create_openai_client(child, {"api_key": kwargs.get("api_key"), "base_url": kwargs.get("base_url")},
                                reason="test", shared=False)


def test_a_delegated_thread_naming_no_route_runs_on_the_delegation_route_and_adds_no_ledger_row(config, connect,
                                                                                                monkeypatch):
    config()  # route B on for chats; delegation keeps its default (off)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-deepseek-key")
    google = FakeGemini(connect)
    result, child = _delegate_from_gemini_chat({"provider": "deepseek", "model": "deepseek-v4-pro"})
    assert result == {"status": "built"}
    assert child["provider"] == "deepseek" and child["model"] == "deepseek-v4-pro"
    assert child["api_key"] == "test-deepseek-key" and "googleapis" not in str(child.get("base_url"))
    from agent.gemini_metered_client import MeteredGeminiClient
    client = _child_client(child)
    try:
        assert not isinstance(client, MeteredGeminiClient)
    finally:
        client.close()
    assert google.requests == [] and connect.item_reads == 0
    assert _ledger_calls() == 0


def test_a_thread_that_does_run_on_route_b_is_charged(config, connect):
    """The contrast: with delegated tasks allowed and no delegation route set, the thread inherits route B,
    builds the metered client and its call adds a ``thread`` row."""
    config(allow={"delegation": True})
    _result, child = _delegate_from_gemini_chat({})
    assert child.get("provider") in (None, "gemini")  # inherits the coordinator's route
    import httpx

    from agent.gemini_metered_client import MeteredGeminiClient, agent_context
    google = FakeGemini(connect)
    client = _child_client({"provider": "gemini", "api_key": gemini_route.ROUTE_KEY_PLACEHOLDER, "base_url": GOOGLE})
    try:
        assert isinstance(client, MeteredGeminiClient)
    finally:
        client.close()
    thread = SimpleNamespace(session_id="thread-1", _delegate_depth=1)
    metered = MeteredGeminiClient(base_url=GOOGLE, context=agent_context(thread),
                                  http_client=httpx.Client(transport=httpx.MockTransport(google.handler)))
    _ask(metered)
    from agent.gemini_ledger import _rows
    assert _rows("SELECT session_id, kind FROM gemini_api_calls", ()) == [{"session_id": "thread-1", "kind": "thread"}]
