"""``api_mode="antigravity_acp"`` turns end to end: a real AIAgent child whose turn runs in the fake
``agy acp``. The prompt is the task text only, the projected rows land in the child's messages, and a
runtime failure is a terminal error with no second process or other route."""

from __future__ import annotations

import os
from dataclasses import replace

import pytest

from agent.antigravity_worker import AntigravityWorker, close_all_workers, idle_worker
from agent.transports.antigravity_acp_options import Requested
from tests.agent._antigravity_fixtures import make_agy, read_log, settings_for


@pytest.fixture(autouse=True)
def _close_workers():
    yield
    close_all_workers("test_teardown")


def _child(tmp_path, mode="ok", *, subagent_id="sa-0-test", goal="Reply with exactly: ok", context=None, **settings):
    from run_agent import AIAgent
    shim, log = make_agy(tmp_path, mode)
    agent = AIAgent(model=None, provider="antigravity-acp", api_mode="antigravity_acp", api_key="no-key-required",
                    base_url=None, quiet_mode=True, skip_context_files=True, skip_memory=True, enabled_toolsets=[])
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    from agent.antigravity_worker import task_prompt
    agent._antigravity_worker = AntigravityWorker(
        settings=replace(settings_for(shim), **settings), executable=str(shim), agent_version="1.5.21", cwd=str(ws),
        model=Requested(None), effort=Requested(None), first_prompt=task_prompt(goal, context),
        owner_home=os.environ.get("HERMES_HOME"), subagent_id=subagent_id, goal=goal)
    return agent, log


def _prompts(log):
    return [e["frame"]["params"]["prompt"] for e in read_log(log)
            if e.get("event") == "recv" and e["frame"].get("method") == "session/prompt"]


def test_turn_returns_final_message_and_sends_task_only(tmp_path):
    agent, log = _child(tmp_path, goal="Reply with exactly: ok use-tool", context="Repo is at /tmp/x")
    result = agent.run_conversation("Reply with exactly: ok use-tool")
    assert result["final_response"] == "ok" and result["completed"] is True
    assert _prompts(log) == [[{"type": "text", "text": "Reply with exactly: ok use-tool\n\nContext:\nRepo is at /tmp/x"}]]
    prompt_text = _prompts(log)[0][0]["text"]
    assert "<tool_call>" not in prompt_text and "function" not in prompt_text
    roles = [m["role"] for m in result["messages"]]
    assert roles[-3:] == ["assistant", "tool", "assistant"]
    assert result["messages"][-3]["tool_calls"][0]["id"] == "agy_call-1"
    prov = result["external_runtime"]
    assert prov["agent"] == "antigravity" and prov["agent_version"] == "1.5.21" and prov["protocol_version"] == 1
    assert prov["model"]["source"] == "antigravity_default" and prov["effort"]["state"] == "antigravity_default"
    assert agent.model == "gemini-4-neon"  # server-reported, not a placeholder
    assert idle_worker("sa-0-test") is agent._antigravity_worker  # parked for a same-session follow-up


def test_follow_up_reuses_the_acp_session(tmp_path):
    agent, log = _child(tmp_path)
    first = agent.run_conversation("Reply with exactly: ok")
    second = agent.run_conversation("Reply with exactly: ok again.", conversation_history=first["messages"])
    assert first["external_runtime"]["acp_session_id"] == second["external_runtime"]["acp_session_id"]
    assert [p[0]["text"] for p in _prompts(log)] == ["Reply with exactly: ok", "Reply with exactly: ok again."]
    assert sum(1 for e in read_log(log) if e.get("event") == "spawn") == 1


def test_crash_mid_turn_is_terminal_without_retry(tmp_path):
    agent, log = _child(tmp_path, "crash_mid_turn")
    result = agent.run_conversation("go")
    assert result["completed"] is False and result["external_status"] == "error"
    assert "process ended during the turn" in result["error"] and "No replacement worker" in result["error"]
    assert "sk-test-planted-secret" not in result["error"]  # stderr is redacted
    assert sum(1 for e in read_log(log) if e.get("event") == "spawn") == 1
    assert agent.provider == "antigravity-acp" and agent.api_mode == "antigravity_acp"


def test_turn_timeout_cancels(tmp_path):
    agent, _ = _child(tmp_path, "slow_cancel", turn_timeout_seconds=0.5)
    result = agent.run_conversation("count")
    assert result["external_status"] == "timeout" and "turn timeout" in result["error"]
    assert agent._antigravity_worker.session.state == "terminal"


def test_startup_failure_is_reported_before_any_prompt(tmp_path):
    agent, log = _child(tmp_path, "auth_required")
    result = agent.run_conversation("go")
    assert result["completed"] is False and "agy acp --login" in result["error"]
    assert _prompts(log) == []
