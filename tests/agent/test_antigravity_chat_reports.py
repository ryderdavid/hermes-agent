"""What agy 1.5.25 reports about a chat, used on route A (hermes-agent-m82.11, gemini-chat-routes GR5): its generated
title (``session_info_update``) names a chat Hermes has not named, never over the owner's; its token ``usage`` and
``usage_update`` feed the chat's usage and context ring; and its tool rows carry agy's own tool name, a Hermes
bridge tool by its Hermes name. Only the fake ``agy`` (tests/fixtures/fake_agy_acp.py) runs; no model call and no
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
FAKE_TITLE = "Listing the workspace files"  # tests/fixtures/fake_agy_acp.py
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
def db(tmp_path):
    from hermes_state import SessionDB
    store = SessionDB(db_path=tmp_path / "state.db")
    yield store
    store.close()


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


# -- 1. agy's title ---------------------------------------------------------------------------------------

def test_agys_title_names_a_chat_hermes_has_not_named(chat, db):
    agent = chat(db)
    result = agent.run_conversation("what files are in this folder")
    assert result["completed"] is True
    assert db.get_session_title(CHAT) == FAKE_TITLE  # over Hermes' instant placeholder, with no title model
    assert db.get_session_title_source(CHAT) == "llm"
    assert [source for _, source in agent._titles] == ["derived", "llm"] and agent._titles[-1][0] == FAKE_TITLE


def test_agys_title_never_replaces_the_owners(chat, db):
    db.create_session(CHAT, source="tui")
    db.set_session_title(CHAT, "My laptop research")
    agent = chat(db)
    assert agent.run_conversation("what files are in this folder")["completed"] is True
    assert agent._antigravity_worker.session.title == FAKE_TITLE  # agy offered one
    assert db.get_session_title(CHAT) == "My laptop research" and db.get_session_title_source(CHAT) == "user"
    assert all(title != FAKE_TITLE for title, _ in agent._titles)


def test_agys_title_never_replaces_a_title_models(chat, db):
    db.create_session(CHAT, source="tui")
    db.set_auto_title(CHAT, "Folder contents question", source="llm")
    agent = chat(db)
    assert agent.run_conversation("what files are in this folder")["completed"] is True
    assert agent._antigravity_worker.session.title == FAKE_TITLE  # agy offered one
    assert db.get_session_title(CHAT) == "Folder contents question"


def test_the_session_keeps_agys_latest_title_and_context(tmp_path):
    from agent.transports.antigravity_acp_session import AntigravitySession
    session = AntigravitySession(object(), "agy", "1.5.25", cwd=str(tmp_path))
    session._on_session_report({"sessionUpdate": "session_info_update", "title": "  First title "})
    session._on_session_report({"sessionUpdate": "session_info_update", "title": None})  # null keeps the last
    session._on_session_report({"sessionUpdate": "usage_update", "used": 2048, "size": 1048576})
    session._on_session_report({"sessionUpdate": "usage_update", "used": "lots", "size": 0})  # not a reading
    assert session.title == "First title"
    assert session.context_usage == {"used": 2048, "size": 1048576}


# -- 2. usage and context ring ----------------------------------------------------------------------------

def test_agys_usage_feeds_the_chats_usage_and_context_ring(chat, db):
    from tui_gateway.server import _get_usage
    agent = chat(db)
    first = agent.run_conversation("one")
    # The prompt result's usage (fake: 1200 in, 800 of them cached, 40 out, 20 thought, 1260 total).
    assert (first["prompt_tokens"], first["completion_tokens"], first["total_tokens"]) == (1200, 40, 1260)
    assert agent.session_input_tokens == 400  # uncached input
    assert (agent.session_cache_read_tokens, agent.session_reasoning_tokens) == (800, 20)
    # The ring is agy's usage_update: the context in use and its window, not the turn's input tokens.
    usage = _get_usage(agent)
    assert (usage["context_used"], usage["context_max"]) == (1500, 1048576)
    assert usage["context_source"] == "provider_usage" and usage["context_estimated"] is False
    assert first["last_prompt_tokens"] == 1500
    second = agent.run_conversation("two", conversation_history=first["messages"])
    assert second["completed"] is True
    assert _get_usage(agent)["context_used"] == 3000
    assert agent.session_prompt_tokens == 2400 and agent.session_api_calls == 2


# -- 3. tool names ----------------------------------------------------------------------------------------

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
