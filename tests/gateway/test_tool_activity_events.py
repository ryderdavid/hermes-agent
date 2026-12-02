"""Live tool frames carry the flat purpose/action_category the history projection replays, on the
session-authority turn and the in-process TUI gateway; a late refinement arrives as one ``tool.purpose``
for the same tool id, and the contracts accept every frame (old fields unchanged)."""

from __future__ import annotations

import json
import os
import threading
from types import SimpleNamespace

import pytest

from gateway.config import Platform
from gateway.run_turn_runner import TurnRunner
from tui_gateway.contracts.registry import EVENTS


@pytest.fixture
def fast_route(monkeypatch):
    with open(os.path.join(os.environ["HERMES_HOME"], "config.yaml"), "w", encoding="utf-8") as fh:
        fh.write("auxiliary:\n  activity_summary:\n    provider: custom\n    model: fast-x\n"
                 "    base_url: http://127.0.0.1:9/v1\n")
    replies: list[str] = []
    monkeypatch.setattr("agent.auxiliary_client.call_llm", lambda **kw: SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=replies.pop(0)))]))
    return replies


def _turn(published, agent):
    turn = object.__new__(TurnRunner)
    turn._ctx = SimpleNamespace(
        source=SimpleNamespace(platform=Platform.LOCAL, chat_id="chat"), _run_still_current=lambda: True,
        _voice_ack_guild=[None], _native_slack_task_cards=False, progress_mode="all", session_id="s",
        progress_queue=None, agent_holder=[agent])
    authority = SimpleNamespace(sessions={"s": SimpleNamespace(tool_progress_mode=None)})
    turn._approval_owner = (authority, "s", 1)
    turn._publish_execution = lambda kind, payload: published.append((kind, payload)) or True
    turn._publish_api_tool = lambda *a, **k: None
    turn._schedule = lambda coro, _message: coro.close()
    return turn


def test_authority_turn_frames_carry_purpose_and_validate():
    published: list = []
    turn = _turn(published, SimpleNamespace(provider="auto", model="m", _session_db=None, session_id="s"))
    turn.combined_tool_start_callback("c1", "skill_view", {"name": "github-pr-workflow"})
    turn.combined_tool_complete_callback("c1", "skill_view", {"name": "github-pr-workflow"}, '{"success": true}')
    start, complete = (payload for kind, payload in published if kind in {"tool.start", "tool.complete"})
    for payload in (start, complete):
        assert (payload["purpose"], payload["action_category"]) == ("Reading the github-pr-workflow skill", "read_skill")
        assert payload["tool_id"] == "c1" and payload["name"] == "skill_view"
    EVENTS["tool.start"].payload.model_validate({k: start[k] for k in ("tool_id", "name", "purpose", "action_category")})
    EVENTS["tool.complete"].payload.model_validate({k: complete[k] for k in ("tool_id", "name", "purpose",
                                                                             "action_category")})


def test_authority_turn_publishes_a_late_refinement_once(fast_route):
    fast_route.append(json.dumps({"items": [{"id": "0", "purpose": "Checking for an existing bug report",
                                             "action_category": "search"}]}))
    published: list = []
    landed = threading.Event()
    turn = _turn(published, SimpleNamespace(provider="custom", model="m", _session_db=None, session_id="s"))
    turn._publish_execution = lambda kind, payload: (published.append((kind, payload)),
                                                     kind == "tool.purpose" and landed.set())
    turn.combined_tool_start_callback("c2", "terminal", {"command": "./tracker find crash"})
    assert landed.wait(5)
    turn.combined_tool_complete_callback("c2", "terminal", {"command": "./tracker find crash"}, '{"exit_code": 0}')
    kinds = [kind for kind, _ in published]
    assert kinds == ["tool.start", "tool.purpose", "tool.complete"]
    start, purpose, complete = (payload for _kind, payload in published)
    assert start["action_category"] == "command" and "purpose" not in start
    assert purpose == {"tool_id": "c2", "name": "terminal", "purpose": "Checking for an existing bug report",
                       "action_category": "search"}
    assert complete["purpose"] == purpose["purpose"] and complete["is_error"] is False
    EVENTS["tool.purpose"].payload.model_validate(purpose)


def test_legacy_review_frame_still_validates():
    EVENTS["review.summary"].payload.model_validate({"text": "💾 Self-improvement review: Memory updated"})
    EVENTS["review.summary"].payload.model_validate({
        "text": "💾 Self-improvement review: Skill 'x' patched", "review_id": "r1",
        "headline": "Name your fork", "explanation": "Handoffs name the fork.", "receipt": ["Skill 'x' patched"]})


def test_tui_gateway_tool_rows_carry_purpose(monkeypatch):
    from tui_gateway import server
    events: list = []
    monkeypatch.setattr(server, "_emit", lambda event, sid, payload=None: events.append((event, payload)))
    monkeypatch.setitem(server._sessions, "tui", {
        "tool_progress_mode": "all", "tool_started_at": {}, "edit_snapshots": {},
        "agent": SimpleNamespace(provider="auto", model="m", _session_db=None, session_id="tui")})
    server._on_tool_start("tui", "v1", "vision_analyze", {"image_url": "/tmp/a.png"})
    server._on_tool_complete("tui", "v1", "vision_analyze", {"image_url": "/tmp/a.png"}, '{"analysis": "a cat"}')
    rows = [payload for event, payload in events if event in {"tool.start", "tool.complete"}]
    assert [(r["purpose"], r["action_category"]) for r in rows] == [("Inspecting an image", "inspect_image")] * 2
