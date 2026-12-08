"""Hermes tools for a route-A chat over the bridge (openspec gemini-chat-routes tasks 4.1-4.4, GR7-GR9).

Real dispatch, a real SessionDB, the real bridge and native executors; the ACP peer is the fake ``agy``
(tests/fixtures/fake_agy_acp.py, mode ``chat``). No real agy, no model call, and outgoing network connections are
refused: the only sockets are the bridge's Unix socket and the relay's pipes.
"""

from __future__ import annotations

import json
import socket
import threading
import time

import pytest

from agent import antigravity_route as route
from agent import antigravity_worker as aw
from agent.transports import surface_mcp_bridge as bridge_mod
from agent.transports.surface_mcp_bridge import bridge_for, scope_for
from tests.agent._antigravity_fixtures import make_agy, read_log
from tests.tui_gateway import test_ui_canvas as fixtures
from tui_gateway import server

gw = fixtures.gw
KEY = "chat"  # the gw fixture's ui-1 session key
# The chat's own toolsets: the ones route A may offer, and the ones it must never offer (GR8).
TOOLSETS = ["skills", "memory", "session_search", "delegation", "terminal", "file", "web", "browser", "cronjob",
            "code_execution", "computer_use", "ui_surfaces", "ui_canvas"]
HERMES = ["skills_list", "skill_view", "memory", "session_search", "delegate_task"]
CARDS = ["ui_render", "ui_ask", "canvas_edit"]
NEVER = {"terminal", "process_manage", "process", "read_file", "write_file", "patch", "search_files", "web_search",
         "web_extract", "execute_code", "computer_use", "send_message", "cronjob_manage", "cronjob", "skill_manage",
         "browser_navigate", "browser_exec"}


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    attempts: list = []
    real = socket.socket.connect

    def refuse(self, address):
        if self.family in (socket.AF_INET, socket.AF_INET6):
            attempts.append(address)
            raise OSError("network blocked in the bridge chat tools test")
        return real(self, address)
    monkeypatch.setattr(socket.socket, "connect", refuse)
    return attempts


@pytest.fixture(autouse=True)
def _clean():
    route.clear_cache()
    yield
    aw.close_all_workers("test_teardown")
    route.clear_cache()


@pytest.fixture
def home(tmp_path, monkeypatch):
    import yaml
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    shim, log = make_agy(tmp_path, "chat")
    (tmp_path / "config.yaml").write_text(yaml.safe_dump({"delegation": {"external_workers": {"antigravity": {
        "command": str(shim), "startup_timeout_seconds": 5, "cancel_timeout_seconds": 2}}}}), encoding="utf-8")
    return log


def _chat_agent(gw, toolsets=TOOLSETS):
    """A chat on route A (``/model gemini-4-neon --provider antigravity``) carrying *toolsets*."""
    from run_agent import AIAgent
    agent = AIAgent(model="gemini-4-neon", provider="antigravity", api_key="no-key-required", base_url="acp://agy",
                    api_mode="antigravity_acp", quiet_mode=True, skip_context_files=True, skip_memory=True,
                    enabled_toolsets=list(toolsets), session_id=KEY, session_db=gw.db)
    gw.sessions["ui-1"]["agent"] = agent  # the live session's own agent: the bridge gives it the chat scope
    return agent


def _logged(log, event):
    return [e for e in read_log(log) if e.get("event") == event]


def _text(result: dict) -> str:
    return result["content"][0]["text"]


def _said(result: dict) -> str:
    """Everything agy said in the turn: text before a tool call is an earlier assistant message, not the final one."""
    texts = [m.get("content") for m in result["messages"] if m.get("role") == "assistant"]
    return "\n".join(t for t in [*texts, result["final_response"]] if isinstance(t, str))


# ── 4.1: the chat-scope tool set ──────────────────────────────────────────────────────────────

def test_agy_lists_the_hermes_tools_and_no_terminal_or_file_tool(gw, home):
    log = home
    gw.advertise()  # the phone draws surfaces
    agent = _chat_agent(gw)
    assert "terminal" in agent.valid_tool_names and "read_file" in agent.valid_tool_names  # on for native turns
    result = agent.run_conversation("MCPLIST:")
    assert result["completed"] is True, result
    listed = result["final_response"].split("MCPLIST -> ", 1)[1].strip().split(",")
    assert listed == CARDS + HERMES
    assert not NEVER & set(listed)
    (servers,) = _logged(log, "mcp_servers")
    assert [s["name"] for s in servers["servers"]] == [bridge_mod.CHAT_SERVER_NAME] == ["hermes"]


def test_without_a_viewer_the_hermes_tools_are_still_offered(gw, home):
    agent = _chat_agent(gw)  # nobody advertised surfaces
    result = agent.run_conversation("MCPLIST:\nMCP: skills_list {}")
    listed = _said(result).split("MCPLIST -> ", 1)[1].splitlines()[0].strip().split(",")
    assert listed == HERMES
    assert "MCP skills_list -> ok" in _said(result), _said(result)


def test_tools_list_follows_the_chat_toolsets_and_memory_setting(gw, monkeypatch):
    gw.advertise()
    agent = _chat_agent(gw, toolsets=["skills", "session_search", "ui_surfaces"])
    assert scope_for(agent, hermes_tools=True).tools == ("ui_render", "ui_ask", "canvas_edit", "skills_list",
                                                          "skill_view", "session_search")  # cards: the viewer's
    agent = _chat_agent(gw)
    agent._memory_store = None  # memory off for the profile: no store is built
    assert "memory" not in scope_for(agent, hermes_tools=True).tools
    # A transport that forwards Hermes' tools in its prompt (the generic ACP client) keeps the card tools only.
    assert scope_for(agent).tools == tuple(CARDS)


def test_mcp_schemas_are_the_chat_models_own_definitions(gw):
    agent = _chat_agent(gw)
    bridge = bridge_for(agent, hermes_tools=True)
    try:
        listed = {t["name"]: t for t in bridge.handle({"id": 1, "method": "tools/list"})["result"]["tools"]}
    finally:
        bridge.close()
    from tools.registry import registry
    own = {t["function"]["name"]: t["function"] for t in agent.tools}
    assert "session_search" not in own  # deferred behind tool_search for the native model: the registry's schema
    for name in HERMES:
        native = own.get(name) or registry.get_schema(name)
        assert listed[name]["inputSchema"] == native["parameters"], name
        assert listed[name]["description"] == native["description"], name


# ── 4.2: the chat's own approval context ──────────────────────────────────────────────────────

@pytest.fixture
def asking_skills_list(monkeypatch):
    """``skills_list``'s native handler, made to raise an approval the way a guarded handler does."""
    import model_tools
    from tools.approval import request_tool_approval
    from tools.registry import registry
    model_tools.get_tool_definitions(enabled_toolsets=["skills"], quiet_mode=True)
    entry = registry._tools["skills_list"]

    def handler(args, **_kw):
        verdict = request_tool_approval("skills_list", "reads the skills folder")
        return json.dumps({"skills": []}) if verdict.get("approved") else json.dumps({"error": verdict["message"]})
    monkeypatch.setattr(entry, "handler", handler)


def test_a_handler_that_needs_approval_asks_on_the_chats_card_and_a_denial_returns_the_native_text(
        gw, asking_skills_list, monkeypatch):
    from tools import approval
    for name, value in {"HERMES_GATEWAY_SESSION": "1", "HERMES_EXEC_ASK": "1", "HERMES_INTERACTIVE": "1"}.items():
        monkeypatch.setenv(name, value)  # the gateway process's own prompts setting (server._enable_gateway_prompts)
    asked: list = []
    approval.register_gateway_notify(KEY, lambda data: asked.append(data))
    agent = _chat_agent(gw)
    bridge = bridge_for(agent, hermes_tools=True)
    out: dict = {}
    try:
        call = threading.Thread(target=lambda: out.setdefault("r", bridge.call("skills_list", {})), daemon=True)
        call.start()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and not asked:
            time.sleep(0.02)
        call.join(timeout=0.1)
        assert asked, f"the chat's approval card was never raised: {out}"
        time.sleep(0.2)
        assert call.is_alive() and "r" not in out  # the call waits for the owner's answer
        assert approval.has_blocking_approval(KEY)
        assert "skills_list" in json.dumps(asked[0])  # this chat's own card, for this call
        assert approval.resolve_gateway_approval(KEY, "deny") == 1
        call.join(timeout=10)
    finally:
        approval.unregister_gateway_notify(KEY)
        bridge.close()
    result = out["r"]
    assert result["isError"] is True
    denial = json.loads(_text(result))["error"]
    assert denial.startswith("BLOCKED") or "denied" in denial.lower(), denial
    # The same handler in a native call of the chat, denied the same way, says the same thing.
    native: dict = {}
    approval.register_gateway_notify(KEY, lambda data: threading.Timer(
        0.05, approval.resolve_gateway_approval, (KEY, "deny")).start())
    from tools.approval_context import reset_current_session_key, set_current_session_key
    token, tokens = set_current_session_key(KEY), server._set_session_context(KEY, ui_session_id="ui-1")
    try:
        from tools.registry import registry
        native["r"] = registry.dispatch("skills_list", {})
    finally:
        server._clear_session_context(tokens)
        reset_current_session_key(token)
        approval.unregister_gateway_notify(KEY)
    assert _text(result) == native["r"]


def test_a_call_after_the_chat_closed_is_refused_with_no_session(gw):
    agent = _chat_agent(gw)
    bridge = bridge_for(agent, hermes_tools=True)
    try:
        gw.sessions.pop("ui-1")
        refused = json.loads(_text(bridge.call("session_search", {"query": "laptop"})))
    finally:
        bridge.close()
    assert refused["reason"] == "no_session"


def test_a_rebuilt_chat_agent_serves_the_calls(gw):
    """A reconnect can rebuild the chat's agent and give it a new session record: calls follow the live one."""
    first = _chat_agent(gw)
    bridge = bridge_for(first, hermes_tools=True)
    try:
        gw.sessions["ui-9"] = gw.sessions.pop("ui-1")  # the reconnected viewer's record, same chat
        from run_agent import AIAgent
        rebuilt = AIAgent(model="gemini-4-neon", provider="antigravity", api_key="no-key-required",
                          base_url="acp://agy", api_mode="antigravity_acp", quiet_mode=True, skip_context_files=True,
                          skip_memory=True, enabled_toolsets=["memory"], session_id=KEY, session_db=gw.db)
        gw.sessions["ui-9"]["agent"] = rebuilt
        stored = json.loads(_text(bridge.call("memory", {"action": "add", "target": "memory",
                                                          "content": "Owner prefers light laptops"})))
    finally:
        bridge.close()
    assert stored.get("success") is True, stored
    assert any("light laptops" in e for e in rebuilt._memory_store.memory_entries)


# ── 4.3: delegate_task detaches ───────────────────────────────────────────────────────────────

def test_delegate_task_through_the_bridge_returns_at_once_even_on_a_joined_session(gw, monkeypatch):
    """The MCP call returns the thread handle without waiting for the thread (GR9), whatever variant the
    session carries; the thread belongs to the chat."""
    from tools import delegate_tool, delegate_tool_dispatch as dispatch
    agent = _chat_agent(gw)
    monkeypatch.setattr(delegate_tool, "session_joins_delegation",
                        lambda a, _real=delegate_tool.session_joins_delegation: True if not
                        delegate_tool._DETACHED_DELEGATION.get() else _real(a))
    seen: dict = {}

    def run_batch(batch, background):
        seen["background"] = background
        seen["joins"] = delegate_tool.session_joins_delegation(batch.parent_agent)
        seen["parent"] = batch.parent_agent
        return json.dumps({"status": "dispatched", "delegation_id": "d-1", "subagent_ids": ["sa-0-x"]})
    monkeypatch.setattr(delegate_tool, "_run_batch", run_batch)
    monkeypatch.setattr(dispatch, "_run_batch", run_batch)
    bridge = bridge_for(agent, hermes_tools=True)
    try:
        started = time.monotonic()
        result = bridge.call("delegate_task", {"goal": "Compare two laptops", "context": "budget 1500"})
        took = time.monotonic() - started
    finally:
        bridge.close()
    assert took < 5, took
    assert result["isError"] is False, _text(result)
    assert json.loads(_text(result))["status"] == "dispatched"
    assert seen == {"background": True, "joins": False, "parent": agent}
    assert delegate_tool.session_joins_delegation(agent) is True  # outside the bridge call the variant stands


def test_a_bridged_thread_reports_back_into_the_same_acp_session(gw, home, monkeypatch):
    """Gemini hands a task to an Antigravity thread: the MCP call returns with its id, the thread belongs to the
    chat, and its report is delivered by the gateway's own poller as a hidden turn into the same ACP session."""
    import queue
    from tools.process_registry import process_registry
    from tools.process_registry_notifications import format_process_notification
    agent = _chat_agent(gw)
    args = {"tasks": [{"goal": "Say ok", "worker_runtime": "antigravity"}]}
    started = time.monotonic()
    first = agent.run_conversation(f"MCP: delegate_task {json.dumps(args)}")
    assert time.monotonic() - started < 5  # the whole turn, agy's start-up included: the call did not wait
    assert first["completed"] is True, first
    assert "MCP delegate_task -> ok" in first["final_response"], first["final_response"]
    assert '"status": "dispatched"' in first["final_response"] and '"mode": "background"' in first["final_response"]
    session_id = first["external_runtime"]["acp_session_id"]

    # The thread finishes: its completion is routed to this chat (its session key and viewer session).
    deadline, evt = time.monotonic() + 30, None
    while time.monotonic() < deadline and evt is None:
        try:
            got = process_registry.completion_queue.get(timeout=0.5)
        except queue.Empty:
            continue
        if got.get("type") == "async_delegation":
            evt = got
    assert evt is not None, "the thread never completed"
    assert evt["session_key"] == KEY and evt["origin_ui_session_id"] == "ui-1" and evt["status"] == "completed", evt

    # The gateway's poller turns it into a hidden turn of this chat; that turn reaches the same ACP session.
    submitted: list = []
    monkeypatch.setattr(server, "_run_prompt_submit", lambda rid, sid, session, text, **kw: submitted.append(
        (sid, text, kw)) or True)
    server._notif_handle_event("ui-1", gw.sessions["ui-1"], evt, set(), process_registry,
                               format_process_notification, None)
    ((sid, text, kw),) = submitted
    assert sid == "ui-1" and kw.get("display_kind") == "async_delegation_complete"
    after = agent.run_conversation(text, conversation_history=first["messages"])
    assert after["completed"] is True and after["external_runtime"]["acp_session_id"] == session_id


# ── 4.4: the MCP instructions ─────────────────────────────────────────────────────────────────

def test_instructions_carry_the_tool_split_and_the_guidance_for_the_offered_tools(gw):
    from agent import prompt_builder as pb
    from ui_surfaces import guidance, payload_form
    gw.advertise()
    agent = _chat_agent(gw)
    bridge = bridge_for(agent, hermes_tools=True)
    try:
        init = bridge.handle({"id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}})
    finally:
        bridge.close()
    text = init["result"]["instructions"]
    assert init["result"]["serverInfo"]["name"] == "hermes"
    assert text.startswith("Use these Hermes tools for memory, skills, past sessions, threads and cards; use your "
                           "own tools for files, shell and the web.")
    assert pb.SESSION_SEARCH_GUIDANCE in text
    assert pb.build_memory_guidance(True, True, skill_manage_available=False) in text
    assert "skills_list" in text and "skill_view" in text and "delegate_task always runs in the background" in text
    assert text.endswith(guidance.prompt_section(tuple(CARDS), payload_form=payload_form.DIRECT_JSON))
    assert "skill_manage" not in text.replace("skill_manage_available", "")

    no_cards = bridge_mod.Scope("chat", agent, ("skills_list", "skill_view", "session_search"))  # no viewer
    bare = bridge_mod.instructions(no_cards, payload_form.DIRECT_JSON)
    assert bridge_mod.TOOL_SPLIT in bare and guidance.SURFACES_GUIDANCE not in bare


# ── GR6: agy's permission asks for the chat's own hermes server (hermes-agent-m82.12) ──────────────────

@pytest.fixture
def cards():
    """``cards(agy_choice)`` -> the chat's approval cards as shown: each is recorded and answered, agy's own asks
    with *agy_choice*, a Hermes approval raised inside a tool with deny."""
    from agent.antigravity_permissions import PATTERN_KEY
    from tools import approval

    def register(agy_choice: str = "once") -> list:
        shown: list = []

        def notify(data):
            shown.append(dict(data))
            choice = agy_choice if data.get("pattern_key") == PATTERN_KEY else "deny"
            threading.Timer(0.05, approval.resolve_gateway_approval, (KEY, choice)).start()
        approval.register_gateway_notify(KEY, notify)
        return shown
    yield register
    approval.unregister_gateway_notify(KEY)


def _answers(log) -> list:
    """The optionId Hermes answered each of agy's permission requests with, in order."""
    return [((e["frame"].get("result") or {}).get("outcome") or {}).get("optionId") for e in read_log(log)
            if e.get("event") == "recv" and "method" not in e["frame"] and str(e["frame"].get("id", "")).startswith("perm")]


def _agy_cards(shown) -> list:
    from agent.antigravity_permissions import PATTERN_KEY
    return [c for c in shown if c.get("pattern_key") == PATTERN_KEY]


def test_agys_ask_for_a_hermes_tool_is_allowed_without_a_card(gw, home, cards):
    log = home
    gw.advertise()  # a viewer that would show the card
    shown = cards()
    agent = _chat_agent(gw)
    result = agent.run_conversation("MCP: skills_list {}")
    assert result["completed"] is True and "MCP skills_list -> ok" in result["final_response"], result
    assert shown == [] and _answers(log) == ["allow"], shown


def test_another_mcp_servers_ask_still_raises_the_chats_card(gw, home, cards):
    """Only the bridge's own server and tools pass: a server of agy's own settings, and names that copy the
    ``mcp_hermes_`` prefix without naming a tool this chat's bridge offers, ask on the card."""
    log = home
    shown = cards("deny")
    agent = _chat_agent(gw)
    result = agent.run_conversation("MCP: skills_list {}\nMCPEXT: mcp_github_list_issues\n"
                                    "MCPEXT: mcp_hermes_terminal\nMCPEXT: mcp_hermes_x_skills_list")
    final = _said(result)
    assert "MCP skills_list -> ok" in final, final
    for name in ("mcp_github_list_issues", "mcp_hermes_terminal", "mcp_hermes_x_skills_list"):
        assert f"MCPEXT {name} -> denied" in final, final
    assert [c["command"] for c in _agy_cards(shown)] == [
        "Run mcp_github_list_issues", "Run mcp_hermes_terminal", "Run mcp_hermes_x_skills_list"]
    assert _answers(log) == ["allow", "deny", "deny", "deny"]


def test_agys_own_edit_and_command_still_raise_the_chats_card(gw, home, tmp_path, cards):
    log = home
    shown = cards("deny")
    agent = _chat_agent(gw)
    target = tmp_path / "notes.txt"
    result = agent.run_conversation(f"MCP: skills_list {{}}\nEDIT: {target} hello\nRUN: echo hi")
    final = _said(result)
    assert "MCP skills_list -> ok" in final and f"EDIT {target} -> denied" in final and "RUN echo hi -> denied" in final
    assert not target.exists()
    assert ["(edit)" in c["description"] for c in shown] == [True, False]
    assert "(execute)" in shown[1]["description"] and len(_agy_cards(shown)) == 2
    assert _answers(log) == ["allow", "reject", "reject"]


def test_a_hermes_tool_needing_hermes_approval_still_asks_on_the_chats_card(gw, home, asking_skills_list,
                                                                           monkeypatch, cards):
    """agy's ask is answered without a card; the tool's own Hermes approval, raised inside the call, is the one
    card the chat shows, and its denial is the call's result."""
    for name, value in {"HERMES_GATEWAY_SESSION": "1", "HERMES_EXEC_ASK": "1", "HERMES_INTERACTIVE": "1"}.items():
        monkeypatch.setenv(name, value)  # the gateway process's own prompts setting (server._enable_gateway_prompts)
    log = home
    shown = cards("once")
    agent = _chat_agent(gw)
    result = agent.run_conversation("MCP: skills_list {}")
    final = result["final_response"]
    assert "MCP skills_list -> error" in final and ("BLOCKED" in final or "denied" in final.lower()), final
    (card,) = shown
    from agent.antigravity_permissions import PATTERN_KEY
    assert card["pattern_key"] != PATTERN_KEY and "skills_list" in json.dumps(card), card
    assert _answers(log) == ["allow"]


def test_identifying_the_hermes_server():
    """The name must be the bridge's chat server plus a tool it offers; kind other (or none); no bridge, no pass."""
    from types import SimpleNamespace
    from agent.antigravity_permissions import ChatPermissionRouter
    scope = bridge_mod.Scope("chat", None, ("ui_render", "skills_list"))
    router = ChatPermissionRouter("k", None, "", bridge=SimpleNamespace(scope=scope))

    def own(**tool):
        return router._own_mcp_call({"toolCall": tool})
    assert own(name="mcp_hermes_skills_list", kind="other") and own(name="mcp_hermes_ui_render")
    assert not own(name="mcp_hermes_skill_view", kind="other")  # not offered to this chat
    assert not own(name="mcp_hermes_skills_list", kind="edit")
    assert not own(name="mcp_hermes_surfaces_ui_render", kind="other")
    assert not own(title="Run mcp_hermes_skills_list", kind="other")  # a title alone never counts
    worker = bridge_mod.Scope("worker", None, ("ui_render",))
    assert not ChatPermissionRouter("k", None, "", bridge=SimpleNamespace(scope=worker))._own_mcp_call(
        {"toolCall": {"name": "mcp_hermes_surfaces_ui_render", "kind": "other"}})
    assert not ChatPermissionRouter("k", None, "")._own_mcp_call(
        {"toolCall": {"name": "mcp_hermes_skills_list", "kind": "other"}})
