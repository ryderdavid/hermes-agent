"""A real agent loop with a scripted model starts an epic run only after the person's yes (hermes-agent-dkt.41).

The agent is a real ``AIAgent`` with the owner-chat toolset; only the model is scripted. The model sees
the real tool schemas, and the loop dispatches its calls through the real executor. Beads and Git are
disposable repositories under the test's temp folder (``tests/tools/test_epic_run_start_tool.py``).
"""

from __future__ import annotations

import json
import re
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from tests.tools.test_epic_run_start_tool import BD, SESSION, _runs, beads_repo, chat

pytestmark = pytest.mark.skipif(BD is None, reason="bd is not installed")


@pytest.fixture(autouse=True)
def _no_background_titles(monkeypatch):
    monkeypatch.setattr("agent.title_generator.maybe_auto_title", lambda *args, **kwargs: None)


def _reply(content="", tool_calls=None):
    message = SimpleNamespace(content=content, tool_calls=tool_calls)
    return SimpleNamespace(choices=[SimpleNamespace(message=message,
                                                    finish_reason="tool_calls" if tool_calls else "stop")],
                           model="test/model", usage=None)


def _tool_call(name, args, n):
    return SimpleNamespace(id=f"call_{n}", type="function",
                           function=SimpleNamespace(name=name, arguments=json.dumps(args)))


def _tool_results(messages, name):
    ids = {tc["id"] for m in messages if m.get("role") == "assistant" for tc in (m.get("tool_calls") or [])
           if tc["function"]["name"] == name}
    return [json.loads(m["content"]) for m in messages if m.get("role") == "tool" and m.get("tool_call_id") in ids]


class ScriptedModel:
    """Answers like a chat model that follows the tools' guidance, reading the conversation it is sent."""

    def __init__(self, chat):
        self.chat = chat
        self.offered: list[set] = []
        self.calls = 0

    def __call__(self, **kwargs):
        self.calls += 1
        self.offered.append({t["function"]["name"] for t in kwargs.get("tools") or []})
        messages = kwargs["messages"]
        user = next(m["content"] for m in reversed(messages) if m["role"] == "user")
        turn = messages[max(i for i, m in enumerate(messages) if m["role"] == "user"):]
        proposals, confirms = _tool_results(turn, "epic_run_propose"), _tool_results(turn, "epic_run_confirm")
        if user.startswith("implement epic"):
            if not proposals:
                return _reply(tool_calls=[_tool_call("epic_run_propose", {
                    "epic_id": self.chat["epic"], "staging_target": "practice", "deploy_grant": True}, self.calls)])
            if len(proposals) == 1:
                seen = proposals[0]["proposal"]
                criteria = {r["issue_id"]: [{"criterion": c["text"], "probe": {
                    "check": "the focused tests pass", "expected": "exit 0", "where": "checkout"}}
                    for c in r["criteria"]] for r in seen["required"]}
                return _reply(tool_calls=[_tool_call("epic_run_propose", {
                    "revise": proposals[0]["digest"], "criteria": criteria,
                    "default_route": {"provider": "openai-codex", "model": "gpt-5.5"},
                    "change_dir": "openspec/changes/fold-composer"}, self.calls)])
            return _reply(proposals[-1]["text"])  # show it and end the turn
        if user.startswith("yes"):
            if not confirms:
                shown = next(m["content"] for m in reversed(messages)
                             if m["role"] == "assistant" and "Digest: " in (m.get("content") or ""))
                digest = re.search(r"Digest: ([0-9a-f]{12})\.", shown).group(1)
                return _reply(tool_calls=[_tool_call("epic_run_confirm", {"digest": digest}, self.calls)])
            return _reply(confirms[-1]["text"])
        return _reply("I can propose an epic run when you ask.")


def test_a_chat_agent_proposes_then_starts_the_run_on_the_persons_yes(chat, tmp_path):
    from hermes_state import SessionDB
    from run_agent import AIAgent

    db = SessionDB(db_path=chat["home"] / "state.db")
    with patch("agent.process_bootstrap.OpenAI"):
        agent = AIAgent(api_key="test-key-1234567890", base_url="https://openrouter.ai/api/v1", model="test/model",
                        quiet_mode=True, session_db=db, session_id=SESSION, skip_context_files=True,
                        skip_memory=True, enabled_toolsets=["epic_run_start"])
    model = ScriptedModel(chat)
    agent.client = MagicMock()
    agent.client.chat.completions.create.side_effect = model
    agent.tool_delay, agent.save_trajectories, agent.compression_enabled = 0, False, False
    try:
        first = agent.run_conversation(f"implement epic {chat['epic']} and deploy it to staging")
        assert first["final_response"].startswith(f"Proposal to run epic {chat['epic']}")
        assert "Nothing starts until you confirm this exact proposal." in first["final_response"]
        assert _runs() == []
        assert {"epic_run_propose", "epic_run_confirm"} <= model.offered[0]

        second = agent.run_conversation("yes, start it", conversation_history=first["messages"])
        assert re.match(r"Run er_[0-9a-f]+ started for epic ", second["final_response"]), second["final_response"]
        [run] = _runs()
        assert json.loads(run["origin"]) == {"session_id": SESSION, "home": str(chat["home"].resolve())}
        assert json.loads(run["terms"])["deploy_grant"] is True
    finally:
        db.close()
