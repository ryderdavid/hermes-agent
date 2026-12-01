"""agy 1.5.21 reports its plan as an ``update_steps`` tool call (``rawInput.steps``), not a ``plan`` update:
the steps reach the progress surfaces as the same plan note, and the call stays one tool call + result."""

from __future__ import annotations

from agent.transports.antigravity_acp_projector import AntigravityACPProjector, ProjectorCallbacks

STEPS = [{"status": "done", "title": "Inspect repo"}, {"status": "in_progress", "title": "Harden checks"}]


def _projector(seen):
    return AntigravityACPProjector(ProjectorCallbacks(on_plan=seen.append))


def test_update_steps_tool_call_publishes_its_steps_as_the_plan_note():
    seen: list[str] = []
    p = _projector(seen)
    p.feed({"sessionUpdate": "tool_call", "toolCallId": "s1", "title": "Run update_steps", "kind": "other",
            "status": "pending", "rawInput": {"steps": STEPS}})
    p.feed({"sessionUpdate": "tool_call_update", "toolCallId": "s1", "status": "completed"})
    assert seen == ["plan: [done] Inspect repo; [in_progress] Harden checks"]
    assert [m["role"] for m in p.messages] == ["assistant", "tool"]


def test_input_arriving_on_an_update_is_kept_and_projected():
    seen: list[str] = []
    p = _projector(seen)
    p.feed({"sessionUpdate": "tool_call", "toolCallId": "s2", "title": "Run update_steps", "kind": "other",
            "status": "pending"})
    p.feed({"sessionUpdate": "tool_call_update", "toolCallId": "s2", "status": "completed",
            "rawInput": {"steps": STEPS[:1]}})
    assert seen == ["plan: [done] Inspect repo"]
    assert '"steps"' in p.messages[0]["tool_calls"][0]["function"]["arguments"]


def test_a_tool_without_steps_adds_no_plan_note():
    seen: list[str] = []
    p = _projector(seen)
    p.feed({"sessionUpdate": "tool_call", "toolCallId": "t", "title": "ls", "kind": "execute", "status": "completed",
            "rawInput": {"command": "ls"}})
    assert seen == []
