"""The assist quick route (``prompt.submit`` ``route: "quick"``, OpenSpec ``assist-service``): one turn on
the quick model, then the session's own model again, on success and on failure.

Two real loopback providers; the assertions are on what each server received.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from run_agent import AIAgent
from tests.fakes.fake_llm_provider import Error, FakeLLMServer, Text, write_hermes_home


def _home(tmp_path, main, quick, context="128000"):
    return write_hermes_home(tmp_path / ".hermes", main.base_url, extra_config=(
        "custom_providers:\n  - name: quick\n"
        f"    base_url: {quick.base_url}\n    models:\n      quick-model:\n        context_length: {context}\n"))


def _agent(home: Path, main_url: str):
    return AIAgent(
        model="fake-model", provider="custom", base_url=main_url, api_key="sk-fake-e2e",
        quiet_mode=True, skip_context_files=True, skip_memory=True, enabled_toolsets=["memory"])


def _arm(agent, quick):
    agent._assist_turn_route = {"provider": "custom", "model": "quick-model", "base_url": quick.base_url,
                                "api_key": "sk-fake-quick", "reasoning_effort": "low"}


def test_quick_turn_runs_on_the_quick_model_then_the_main_model_returns(tmp_path, monkeypatch):
    with FakeLLMServer([Text("main one"), Text("main two")]) as main, FakeLLMServer([Text("quick reply")]) as quick:
        monkeypatch.setenv("HERMES_HOME", str(_home(tmp_path, main, quick)))
        agent = _agent(tmp_path / ".hermes", main.base_url)
        effort_before = agent.reasoning_config
        first = agent.run_conversation("a careful question")
        _arm(agent, quick)
        routed = agent.run_conversation("thanks!", conversation_history=first["messages"])
        assert routed["final_response"] == "quick reply"
        assert agent._assist_route_result == {"routed": True, "provider": "custom", "model": "quick-model"}
        assert agent._assist_turn_route is None
        last = agent.run_conversation("and another careful question", conversation_history=routed["messages"])

        assert [r["model"] for r in quick.main_requests()] == ["quick-model"]
        assert [r["model"] for r in main.main_requests()] == ["fake-model", "fake-model"]
        # The quick model saw the chat's history, and the main model sees the quick exchange afterwards.
        quick_said = [m["content"] for m in quick.main_requests()[0]["messages"] if m["role"] != "system"]
        assert quick_said[:2] == ["a careful question", "main one"]
        main_saw = [m["content"] for m in main.main_requests()[-1]["messages"] if m["role"] != "system"]
        assert "thanks!" in main_saw and "quick reply" in main_saw
        assert last["final_response"] == "main two"
        assert (agent.model, agent.base_url.rstrip("/")) == ("fake-model", main.base_url.rstrip("/"))
        assert agent.reasoning_config == effort_before


def test_a_failed_quick_turn_still_restores_the_main_model(tmp_path, monkeypatch):
    with FakeLLMServer([Text("main one"), Text("main two")]) as main, \
            FakeLLMServer([Error(400, "bad request")] * 4) as quick:
        monkeypatch.setenv("HERMES_HOME", str(_home(tmp_path, main, quick)))
        agent = _agent(tmp_path / ".hermes", main.base_url)
        first = agent.run_conversation("a careful question")
        _arm(agent, quick)
        failed = agent.run_conversation("thanks!", conversation_history=first["messages"])
        assert failed.get("failed") or failed.get("error") or not failed.get("completed", True)
        assert quick.main_requests(), "the quick model was asked"
        assert (agent.model, agent.base_url.rstrip("/")) == ("fake-model", main.base_url.rstrip("/"))
        assert agent._assist_turn_route is None and getattr(agent, "_voice_route_state", None) is None

        after = agent.run_conversation("next question", conversation_history=first["messages"])
        assert after["final_response"] == "main two"
        assert [r["model"] for r in main.main_requests()] == ["fake-model", "fake-model"]


def test_a_chat_too_large_for_the_quick_model_stays_on_the_main_model(tmp_path, monkeypatch):
    with FakeLLMServer([Text("main one"), Text("main two")]) as main, FakeLLMServer([]) as quick:
        monkeypatch.setenv("HERMES_HOME", str(_home(tmp_path, main, quick, context="1000")))
        agent = _agent(tmp_path / ".hermes", main.base_url)
        first = agent.run_conversation("a careful question")
        _arm(agent, quick)
        agent.run_conversation("thanks!", conversation_history=first["messages"])
        assert quick.main_requests() == []
        assert [r["model"] for r in main.main_requests()] == ["fake-model", "fake-model"]
        assert agent._assist_route_result == {"routed": False}


def test_an_unarmed_turn_is_untouched(tmp_path, monkeypatch):
    with FakeLLMServer([Text("main one")]) as main, FakeLLMServer([]) as quick:
        monkeypatch.setenv("HERMES_HOME", str(_home(tmp_path, main, quick)))
        agent = _agent(tmp_path / ".hermes", main.base_url)
        agent.run_conversation("a careful question")
        assert quick.main_requests() == [] and getattr(agent, "_assist_route_result", None) is None
