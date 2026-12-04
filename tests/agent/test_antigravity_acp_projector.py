"""ACP ``session/update`` projection: strict role alternation, at most one assistant and one tool entry per
item, stable ids across replay, and plan as a progress note only."""

from __future__ import annotations

from agent.transports.antigravity_acp_projector import AntigravityACPProjector, ProjectorCallbacks

UPDATES = [
    {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": "think"}},
    {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "Looking. "}},
    {"sessionUpdate": "tool_call", "toolCallId": "t1", "title": "ls", "kind": "execute", "status": "pending",
     "rawInput": {"command": "ls"}},
    {"sessionUpdate": "tool_call_update", "toolCallId": "t1", "status": "in_progress"},
    {"sessionUpdate": "tool_call_update", "toolCallId": "t1", "status": "completed",
     "content": [{"type": "content", "content": {"type": "text", "text": "a.txt"}}]},
    {"sessionUpdate": "plan", "entries": [{"content": "Answer", "status": "completed"}]},
    {"sessionUpdate": "tool_call", "toolCallId": "t2", "title": "edit", "kind": "edit", "status": "pending"},
    {"sessionUpdate": "tool_call_update", "toolCallId": "t2", "status": "failed",
     "content": [{"type": "content", "content": {"type": "text", "text": "denied"}}]},
    {"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "done"}},
    {"sessionUpdate": "available_commands_update", "availableCommands": []},
]


def _project(events):
    seen = {"plan": [], "tools": []}
    p = AntigravityACPProjector(ProjectorCallbacks(
        on_plan=seen["plan"].append,
        on_tool_completed=lambda cid, name, args, result, err, dur: seen["tools"].append((cid, name, err))))
    for update in events:
        p.feed(update)
    final = p.finish()
    return p, final, seen


def test_alternation_and_entries():
    p, final, seen = _project(UPDATES)
    roles = [m["role"] for m in p.messages]
    assert roles == ["assistant", "tool", "assistant", "tool", "assistant"]
    first, tool1, second, tool2, last = p.messages
    assert first["content"] == "Looking. " and first["reasoning"] == "think"
    assert len(first["tool_calls"]) == 1 and first["tool_calls"][0]["id"] == "agy_t1"
    assert tool1 == {"role": "tool", "tool_call_id": "agy_t1", "content": "a.txt"}
    assert second["content"] is None and second["tool_calls"][0]["function"]["name"] == "antigravity.edit"
    assert tool2["content"] == "[error] denied"
    assert last == {"role": "assistant", "content": "done"} and final == "done"
    assert p.tool_iterations == 2
    assert seen["plan"] == ["plan: [completed] Answer"]
    assert seen["tools"] == [("agy_t1", "antigravity.execute", False), ("agy_t2", "antigravity.edit", True)]


def test_ids_stable_across_replay():
    a, _, _ = _project(UPDATES)
    b, _, _ = _project(UPDATES)
    assert a.messages == b.messages


def test_message_only_turn():
    p, final, _ = _project([{"sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "ok"}}])
    assert p.messages == [{"role": "assistant", "content": "ok"}] and final == "ok"
