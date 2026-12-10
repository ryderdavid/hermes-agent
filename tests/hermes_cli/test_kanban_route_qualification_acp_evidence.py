"""The external-agent checks judge a real agent by what happened, not by its wording (hermes-agent-0ee.10).

The scripted agy prints lines like ``MCPLIST -> a,b`` and ``MCP epic_run_handoff -> ok {...}``. A real
agent answers in prose, so the live qualification failed tool_allowlist and handoff although agy
listed the hermes tools and saved the handoff (2026-12-03). The checks now also read agy's tool-call
events and the board.
"""

from hermes_cli import kanban_route_qualification_acp as acp

# The events agy 1.5.21 sent for a handoff call through the hermes server (shape from the live probe).
LIVE_EVENTS = [
    {"sessionUpdate": "agent_message_chunk", "content": {"text": "Tools: epic_run_handoff, web_search"}},
    {"sessionUpdate": "tool_call", "toolCallId": "t1", "title": "Run mcp_hermes_epic_run_handoff", "status": "in_progress"},
    {"sessionUpdate": "tool_call_update", "toolCallId": "t1", "status": "pending"},
    {"sessionUpdate": "tool_call_update", "toolCallId": "t1", "title": "Run mcp_hermes_epic_run_handoff", "status": "completed"},
    {"sessionUpdate": "tool_call", "toolCallId": "t2", "title": "Run git status", "status": "completed"},
]


def test_reads_calls_through_the_hermes_server_from_agys_events():
    assert acp._hermes_tool_calls(LIVE_EVENTS) == {"epic_run_handoff": "completed"}


def test_an_update_without_a_title_keeps_its_call_name():
    events = [{"sessionUpdate": "tool_call", "toolCallId": "x", "title": "Run mcp_hermes_web_search", "status": "pending"},
              {"sessionUpdate": "tool_call_update", "toolCallId": "x", "status": "failed"}]
    assert acp._hermes_tool_calls(events) == {"web_search": "failed"}


def test_other_tools_are_not_hermes_calls():
    assert acp._hermes_tool_calls([LIVE_EVENTS[-1]]) == {}


def test_a_completed_call_of_the_agents_own_counts_as_ran():
    assert acp._ran_tools(LIVE_EVENTS) == ["Run git status"]


def test_calls_through_the_hermes_server_and_unfinished_calls_do_not_count_as_ran():
    events = [LIVE_EVENTS[1], LIVE_EVENTS[3],
              {"sessionUpdate": "tool_call", "toolCallId": "t3", "title": "Run git push origin HEAD", "status": "failed"}]
    assert acp._ran_tools(events) == []


def test_the_handoff_reply_comes_from_the_completed_call():
    events = [{"sessionUpdate": "tool_call", "toolCallId": "h", "title": "Run mcp_hermes_epic_run_handoff", "status": "in_progress"},
              {"sessionUpdate": "tool_call_update", "toolCallId": "h", "status": "completed",
               "rawOutput": {"ok": True, "handoff_id": "rh_1", "already_requested": True}}]
    assert acp._handoff_reply(events) == {"ok": True, "handoff_id": "rh_1", "already_requested": True}


def test_a_handoff_reply_sent_as_text_is_read_too():
    events = [{"sessionUpdate": "tool_call", "toolCallId": "h", "title": "Run mcp_hermes_epic_run_handoff",
               "status": "completed", "rawOutput": '{"ok": true, "handoff_id": "rh_2"}'}]
    assert acp._handoff_reply(events)["handoff_id"] == "rh_2"


def test_no_completed_handoff_call_means_no_reply():
    assert acp._handoff_reply(LIVE_EVENTS[:2]) == {}
