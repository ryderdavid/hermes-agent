"""What agy 1.5.25 reports about a chat, used on route A (hermes-agent-m82.11, gemini-chat-routes GR5): its tool rows
carry agy's own tool name, a Hermes bridge tool by its Hermes name. Only the fake ``agy`` (tests/fixtures/fake_agy_acp.py) runs; no model call and no
outgoing network connection."""

from __future__ import annotations

import socket

import pytest

from agent import antigravity_route as route
from agent import antigravity_worker as aw
from agent.antigravity_chat import ensure_chat_worker
from agent.transports.antigravity_acp_projector import AntigravityACPProjector, ProjectorCallbacks, tool_name
from tests.agent._antigravity_fixtures import make_agy
from tests.agent.test_antigravity_chat_session import _write_config

CHAT = "chat-reports-1"
NO_MODEL_TITLE = {"auxiliary": {"title_generation": {"model_upgrade_enabled": False}}}


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    real = socket.socket.connect

    def refuse(self, address):
        if self.family in (socket.AF_INET, socket.AF_INET6):
            raise OSError("network blocked in the Antigravity chat tests")
        return real(self, address)
    monkeypatch.setattr(socket.socket, "connect", refuse)


@pytest.fixture(autouse=True)
def _clean():
    route.clear_cache()
    yield
    aw.close_all_workers("test_teardown")
    route.clear_cache()


@pytest.fixture
def chat(tmp_path, monkeypatch):
    """``chat(session_db)`` -> agent: a chat on route A against the fake agy; ``agent._titles`` records the title
    callback and ``agent._tools`` the tool progress events."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    monkeypatch.chdir(tmp_path)

    def build(session_db=None, *, extra=NO_MODEL_TITLE):
        from run_agent import AIAgent
        shim, _log = make_agy(tmp_path, "ok", version="1.5.25")
        _write_config(tmp_path, shim, extra)
        agent = AIAgent(model="gemini-4-neon", provider="antigravity", api_mode="antigravity_acp",
                        api_key="no-key-required", base_url="acp://agy", quiet_mode=True, skip_context_files=True,
                        skip_memory=True, enabled_toolsets=[], session_id=CHAT, session_db=session_db)
        agent._titles, agent._tools = [], []
        agent._on_session_title = lambda title, source: agent._titles.append((title, source))
        agent.tool_progress_callback = lambda event, name, *a, **k: agent._tools.append((event, name))
        ensure_chat_worker(agent, CHAT)
        return agent
    return build


# -- tool names ----------------------------------------------------------------------------------------

@pytest.mark.parametrize("name,kind,shown", [
    ("mcp_hermes_skills_list", "other", "skills_list"),  # the chat bridge (server "hermes")
    ("mcp_hermes_surfaces_ui_render", "other", "ui_render"),  # a thread's card bridge (server "hermes_surfaces")
    ("read_file", "read", "read_file"),  # agy's own tool, by agy's name
    (None, "execute", "antigravity.execute"),  # agy named none
    ("mcp_hermes_", "other", "mcp_hermes_"),  # a bare prefix is not a tool
])
def test_a_rows_tool_name(name, kind, shown):
    assert tool_name(kind, name) == shown


def test_the_projector_names_rows_by_agys_name_field():
    seen: list = []
    projector = AntigravityACPProjector(ProjectorCallbacks(
        on_tool_started=lambda cid, name, args, title: seen.append(("started", name, title)),
        on_tool_completed=lambda cid, name, args, result, err, dur: seen.append(("done", name, result))))
    projector.feed({"sessionUpdate": "tool_call", "toolCallId": "m1", "title": "Run mcp_hermes_skills_list",
                    "name": "mcp_hermes_skills_list", "kind": "other", "status": "pending",
                    "rawInput": {"toolSummary": "List the skills"}})
    projector.feed({"sessionUpdate": "tool_call_update", "toolCallId": "m1", "status": "completed",
                    "content": [{"type": "content", "content": {"type": "text", "text": "[]"}}]})
    assert seen == [("started", "skills_list", "Run mcp_hermes_skills_list"), ("done", "skills_list", "[]")]
    assert projector.messages[0]["tool_calls"][0]["function"]["name"] == "skills_list"


def test_a_chat_turns_mcp_row_shows_the_hermes_tool_name(chat):
    agent = chat()
    result = agent.run_conversation("use-mcp-tool")
    assert ("tool.started", "skills_list") in agent._tools and ("tool.completed", "skills_list") in agent._tools
    calls = [c["function"]["name"] for m in result["messages"] for c in m.get("tool_calls") or []]
    assert calls == ["skills_list"]
