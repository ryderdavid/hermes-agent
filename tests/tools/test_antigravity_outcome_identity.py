"""An Antigravity worker's ACP-confirmed identity and its own reported plan survive past the live roster:
the authoritative ``subagent.complete`` and the completion annotation (the reopened chat's replay) carry the
same ``runtime`` object as the ``subagent.list`` row, and agy's ``update_steps`` plan reaches every surface as
structured steps on ``subagent.progress`` (not as hidden reasoning), the roster row and the result entry.

Real ``delegate_task`` → real child AIAgent → fake ``agy acp`` (tests/fixtures/fake_agy_acp.py)."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from agent.antigravity_worker import close_all_workers
from tests.agent._antigravity_fixtures import make_agy
from tests.tools.test_delegate_antigravity_e2e import _parent

STEPS = [{"status": "done", "text": "Inspect repo"}, {"status": "in_progress", "text": "Harden checks"}]
NOTE = "plan: [done] Inspect repo; [in_progress] Harden checks"


@pytest.fixture(autouse=True)
def _cleanup():
    yield
    close_all_workers("test_teardown")


def _delegate(tmp_path, goal="use-steps then reply"):
    (tmp_path / "ws").mkdir(exist_ok=True)
    shim, _log = make_agy(tmp_path, "ok")
    cfg = {"external_workers": {"antigravity": {"command": str(shim), "startup_timeout_seconds": 5}}}
    events: list[tuple[str, object, dict]] = []
    rows: list[dict] = []

    def progress(event, _name=None, preview=None, _args=None, **kw):
        from tools.delegate_tool_registry import list_active_subagents
        events.append((event, preview, kw))
        rows.extend(list_active_subagents())

    with patch("tools.delegate_tool._load_config", return_value=cfg):
        from tools.delegate_tool import delegate_task
        parent = _parent(tmp_path)
        parent.tool_progress_callback = progress
        result = json.loads(delegate_task(tasks=[{
            "goal": goal, "worker_runtime": "antigravity", "worker_model": "Gemini 4 Carbon",
            "reasoning_effort": "medium"}], parent_agent=parent, background=False))
    return result["results"][0], events, rows


def _wire(event_type, preview, kw, *, show_reasoning=False):
    """The frame both gateway surfaces emit (tui_gateway + gateway session authority share this projection),
    checked against the closed ``SubagentEventPayload`` contract."""
    from tui_gateway.contracts.registry import check_payload
    from tui_gateway.tool_progress import _subagent_payload
    payload = _subagent_payload(event_type, None, preview, kw, show_reasoning=show_reasoning)
    check_payload(event_type, payload)
    return payload


def test_update_steps_plan_is_structured_progress_not_reasoning(tmp_path):
    entry, events, rows = _delegate(tmp_path)
    assert entry["status"] == "completed"
    plans = [(preview, kw) for event, preview, kw in events if event == "subagent.progress" and "plan" in kw]
    assert plans == [(NOTE, plans[0][1])] and plans[0][1]["plan"] == STEPS  # once, though repeated on the update
    assert not any(event == "subagent.thinking" and str(preview or "").startswith("plan:")
                   for event, preview, _ in events)
    frame = _wire("subagent.progress", *plans[0])  # reasoning hidden: the plan is not chain of thought
    assert frame["plan"] == STEPS and frame["text"] == NOTE
    # Roster row (reconnect / attach reads the latest plan) and the result entry carry it too.
    assert [r.get("plan") for r in rows if r.get("plan")][-1] == STEPS
    assert entry["plan"] == STEPS


def test_complete_carries_the_roster_runtime_and_the_plan(tmp_path):
    entry, events, rows = _delegate(tmp_path)
    by_event = {event: kw for event, _p, kw in events}
    assert "runtime" not in by_event["subagent.spawn_requested"]  # nothing before the ACP session confirms
    live = by_event["subagent.progress"]["runtime"]
    roster = next(r["runtime"] for r in rows if r.get("runtime", {}).get("model"))
    assert live == roster and live["model"]["value"] == "gemini-4-carbon" and live["model"]["confirmed"] is True
    assert live["effort"] == {"requested": "medium", "value": "medium", "source": "explicit", "state": "acknowledged"}
    complete = by_event["subagent.complete"]
    assert complete["runtime"] == entry["runtime"]
    assert {k: complete["runtime"][k] for k in ("kind", "agent", "acp_session_id", "model", "effort")} == \
        {k: roster[k] for k in ("kind", "agent", "acp_session_id", "model", "effort")}
    assert complete["plan"] == STEPS
    frame = _wire("subagent.complete", None, complete)
    assert frame["runtime"]["model"]["value"] == "gemini-4-carbon" and frame["plan"] == STEPS


def test_completion_annotation_replays_runtime_and_plan(tmp_path):
    entry, _events, _rows = _delegate(tmp_path)
    from tui_gateway.session_notifications import _async_delegation_display_metadata
    meta = _async_delegation_display_metadata({
        "delegation_id": "deleg_1", "goals": ["use-steps then reply"], "results": [entry]})
    thread = meta["threads"][0]
    assert thread["subagent_id"] == entry["subagent_id"]
    assert thread["runtime"] == entry["runtime"] and thread["runtime"]["model"]["confirmed"] is True
    assert thread["plan"] == STEPS
    json.dumps(meta)  # stored as the completion row's display_metadata


def test_acp_plan_update_publishes_and_plain_tools_add_none(tmp_path):
    entry, _events, _rows = _delegate(tmp_path, goal="Reply ok")
    # The fake's ordinary ACP ``plan`` update still publishes its (real) single step.
    assert entry["plan"] == [{"status": "completed", "text": "Answer"}]
    from agent.transports.antigravity_acp_projector import AntigravityACPProjector, ProjectorCallbacks
    seen: list = []
    p = AntigravityACPProjector(ProjectorCallbacks(on_plan_steps=seen.append))
    p.feed({"sessionUpdate": "tool_call", "toolCallId": "t", "title": "ls", "kind": "execute",
            "status": "completed", "rawInput": {"command": "ls"}})
    assert seen == []


def test_live_transcript_keeps_the_plan_line(tmp_path):
    entry, _events, _rows = _delegate(tmp_path)
    log = Path(entry["live_transcript"]).read_text(encoding="utf-8")
    assert NOTE in log


def test_roster_contract_accepts_the_plan():
    from tui_gateway.contracts.profiles_vault_complete_foreign_subagents import SubagentSnapshot
    row = SubagentSnapshot.model_validate({"subagent_id": "sa-0-1", "plan": STEPS,
                                           "runtime": {"kind": "external", "agent": "antigravity"}})
    assert [s.text for s in row.plan] == ["Inspect repo", "Harden checks"]
