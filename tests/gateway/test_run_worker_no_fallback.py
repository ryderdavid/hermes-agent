"""Run workers never use ``fallback_providers`` (hermes-agent-dkt.29, task 6.3).

Spec: beads-epic-runner, requirement "No silent fallback between providers". A managed Kanban
worker gets its fallback chain from the owner (``construct_v1``) and walks it again when its
primary credential fails to resolve (``worker_route``). An epic-run card's worker gets an empty
chain on both sides, whatever the profile configures; an ordinary card keeps the profile's.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

from gateway import session_worker_construct as construct

CHAIN = [{"provider": "openrouter", "model": "anthropic/claude-sonnet-4"}]
RUN_CARD = json.dumps({"task_id": "t_1", "run_worker": {"run_id": "er_1", "task_id": "t_1"}})
ORDINARY_CARD = json.dumps({"task_id": "t_2"})


def _authority():
    return SimpleNamespace(runner=SimpleNamespace(_refresh_fallback_model=lambda: list(CHAIN)))


def _policy(kanban_json, **over):
    return SimpleNamespace(kanban_json=kanban_json, safe_mode=False, ignore_user_config=False, **over)


def test_the_owner_sends_a_run_worker_an_empty_fallback_chain():
    assert construct._fallback_chain(_authority(), _policy(RUN_CARD)) == []
    assert construct._fallback_chain(_authority(), _policy(ORDINARY_CARD)) == CHAIN
    assert construct._fallback_chain(_authority(), _policy(None)) == CHAIN


def _frame(kanban_json, chain):
    inputs = {"fallback_model": chain, "ephemeral_system_prompt": None, "prefill_messages": None}
    return {"policy": {"kanban_json": kanban_json, "request_json": json.dumps({"construct_v1": inputs})}}


def test_the_run_worker_child_drops_any_fallback_chain_it_is_sent():
    assert construct.construct_kwargs(_frame(RUN_CARD, CHAIN))["fallback_model"] == []
    assert construct.construct_kwargs(_frame(ORDINARY_CARD, CHAIN))["fallback_model"] == CHAIN


def test_a_run_worker_never_resolves_its_route_through_the_fallback_chain(monkeypatch):
    """``worker_route`` walks the chain it is given on a primary AuthError: a run worker's is empty."""
    seen = {}

    def route_runtime(policy, frozen, model, key):
        seen["fallback_providers"] = frozen.get("fallback_providers")
        return {"api_key": "k", "base_url": "https://chatgpt.com/backend-api/codex",
                "api_mode": "codex_responses", "provider": "openai-codex"}, None

    monkeypatch.setattr(construct, "route_runtime", route_runtime)
    policy = SimpleNamespace(effective=lambda: ({"model": {"provider": "openai-codex"},
                                                 "fallback_providers": list(CHAIN)}, "gpt-6.2-sol"))
    kwargs = {"api_key": None, **construct.construct_kwargs(_frame(RUN_CARD, CHAIN))}
    construct.worker_route(policy, kwargs)
    assert seen["fallback_providers"] == []
