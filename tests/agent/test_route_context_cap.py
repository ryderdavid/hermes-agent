"""An epic-run route's context cap reaches the agent built for it (hermes-agent-dkt.59).

``model.context_length`` caps only the default model, so a run worker on a local Ollama route
asked for the model's full window (262144 tokens for ``ornith:9b``, about 15 GB). The route's cap
(agent/route_context_cap.py) is now the explicit window for that endpoint and model: the
``num_ctx`` the request carries, and the compressor's budget.
"""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from agent.route_context_cap import (
    bind_route_context, clear_route_context_lengths, route_context_length, route_context_scope,
    set_route_context_length,
)

OLLAMA = "http://localhost:11434/v1"
MODEL = "ornith:9b"
MODEL_MAX = 262144


@pytest.fixture(autouse=True)
def _clean_registry():
    clear_route_context_lengths()
    yield
    clear_route_context_lengths()


def _window(*_args, **kwargs):
    # The real resolver honours an explicit window; without one, the server reports the model max.
    return kwargs.get("config_context_length") or MODEL_MAX


def _build_agent(*, model=MODEL, base_url=OLLAMA, provider="custom", cfg=None):
    import agent.context_compressor as cc_mod
    cfg = cfg if cfg is not None else {"agent": {}, "model": {}}
    with (
        patch("model_tools.get_tool_definitions", return_value=[]),
        patch("model_tools.check_toolset_requirements", return_value={}),
        patch("agent.process_bootstrap.OpenAI"),
        patch("hermes_cli.config.load_config", return_value=cfg),
        patch("hermes_cli.config.load_config_readonly", return_value=cfg),
        patch("agent.model_metadata.get_model_context_length", side_effect=_window),
        patch.object(cc_mod, "get_model_context_length", side_effect=_window),
        # Ollama's /api/show reports the GGUF maximum.
        patch("agent.agent_init_ollama.query_ollama_num_ctx", return_value=MODEL_MAX),
    ):
        from run_agent import AIAgent
        return AIAgent(model=model, provider=provider, api_key="ollama", base_url=base_url,
                       quiet_mode=True, skip_context_files=True, skip_memory=True)


def _request_num_ctx(agent):
    kwargs = agent._build_api_kwargs([{"role": "user", "content": "hi"}], [])
    return ((kwargs.get("extra_body") or {}).get("options") or {}).get("num_ctx")


def test_a_capped_local_route_requests_the_cap_not_the_model_maximum():
    set_route_context_length(OLLAMA, MODEL, 65536)
    agent = _build_agent()
    assert agent._ollama_num_ctx == 65536
    assert _request_num_ctx(agent) == 65536
    assert agent.context_compressor.context_length == 65536
    assert agent.context_compressor.threshold_tokens < 65536


def test_without_a_cap_the_agent_still_asks_for_the_model_maximum():
    """The behaviour the bead fixes, kept for agents that are not on a capped route."""
    agent = _build_agent()
    assert agent._ollama_num_ctx == MODEL_MAX
    assert _request_num_ctx(agent) == MODEL_MAX


def test_the_route_cap_beats_the_default_models_settings():
    """``model.context_length`` / ``model.ollama_num_ctx`` describe the default model, not the route."""
    set_route_context_length(OLLAMA + "/", MODEL, 65536)  # endpoint spelling is normalised
    agent = _build_agent(cfg={"agent": {}, "model": {"default": MODEL, "provider": "custom",
                                                     "base_url": OLLAMA, "context_length": 200000,
                                                     "ollama_num_ctx": 131072}})
    assert agent._ollama_num_ctx == 65536
    assert agent.context_compressor.context_length == 65536


def test_a_cap_for_another_endpoint_or_model_does_not_apply():
    set_route_context_length("http://127.0.0.1:1234/v1", MODEL, 65536)
    set_route_context_length(OLLAMA, "other:7b", 65536)
    agent = _build_agent()
    assert agent._ollama_num_ctx == MODEL_MAX


def test_hosted_agent_is_unchanged():
    set_route_context_length(OLLAMA, MODEL, 65536)
    agent = _build_agent(model="gpt-6.2-sol", base_url="https://openrouter.ai/api/v1", provider="openrouter")
    assert agent._ollama_num_ctx is None
    assert agent.context_compressor.context_length == MODEL_MAX


def test_runtime_rederivation_keeps_the_route_cap():
    from agent.agent_init import config_context_length_for_runtime
    set_route_context_length(OLLAMA, MODEL, 65536)
    agent = _build_agent()
    assert config_context_length_for_runtime(agent, {"model": {}}) == 65536


def test_bind_replaces_and_scope_restores():
    set_route_context_length("http://127.0.0.1:1234/v1", "x", 70000)
    bind_route_context({"endpoint": OLLAMA, "model": MODEL, "context_length": 65536})
    assert route_context_length(OLLAMA, MODEL) == 65536
    assert route_context_length("http://127.0.0.1:1234/v1", "x") is None
    bind_route_context(None)
    assert route_context_length(OLLAMA, MODEL) is None
    with route_context_scope(OLLAMA, MODEL, 80000):
        assert route_context_length(OLLAMA, MODEL) == 80000
    assert route_context_length(OLLAMA, MODEL) is None
    assert json.dumps(route_context_length(None, MODEL)) == "null"
