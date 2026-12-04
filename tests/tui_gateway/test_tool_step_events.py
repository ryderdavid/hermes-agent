"""hermes-agent-1ag.1: tool events and stored tool rows carry the step a call belongs to."""

from types import SimpleNamespace

from agent import step_narration
from tui_gateway import server
from tui_gateway.contracts.events import ToolCompletePayload, ToolStartPayload


def _agent():
    agent = SimpleNamespace(interim_assistant_callback=lambda *a, **k: None)
    step_narration.begin_turn(agent)
    step_narration.note_interim(agent, "Comparing the app's request with the gateway.")
    step_narration.begin_batch(agent, 2)
    return agent


def test_start_complete_and_stored_row_carry_the_step(monkeypatch):
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(server, "_emit", lambda event_type, sid, payload: events.append((event_type, payload)))
    monkeypatch.setitem(server._sessions, "step-test",
                        {"tool_progress_mode": "all", "tool_started_at": {}, "agent": _agent()})

    args = {"path": "/repo/lib/project_board_client.dart"}
    server._on_tool_start("step-test", "call-1", "read_file", args)
    stored = server._prepare_tool_result_metadata("step-test", "call-1", "read_file", args, "contents")
    server._on_tool_complete("step-test", "call-1", "read_file", args, "contents")

    step = {"id": "1", "text": "Comparing the app's request with the gateway.", "calls": 2}
    start = next(p for e, p in events if e == "tool.start")
    complete = next(p for e, p in events if e == "tool.complete")
    assert start["step"] == step and complete["step"] == step
    assert start["purpose"] == "Reading project_board_client.dart"
    assert start["purpose_done"] == "Read project_board_client.dart"
    assert stored["tool_step"] == step
    # The wire contracts accept the new fields (extra="forbid").
    ToolStartPayload.model_validate(start)
    ToolCompletePayload.model_validate({k: v for k, v in complete.items() if k != "result"})


def test_no_step_before_the_first_batch(monkeypatch):
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(server, "_emit", lambda event_type, sid, payload: events.append((event_type, payload)))
    agent = SimpleNamespace(interim_assistant_callback=None)
    step_narration.begin_turn(agent)
    monkeypatch.setitem(server._sessions, "nostep-test",
                        {"tool_progress_mode": "all", "tool_started_at": {}, "agent": agent})
    server._on_tool_start("nostep-test", "call-1", "web_search", {"query": "x"})
    assert "step" not in events[0][1]


def test_history_rows_carry_the_stored_step():
    step = {"id": "2", "text": "Running the widget tests.", "calls": 1}
    history = [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": "", "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "web_search", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "ok",
         "display_metadata": {"tool_step": step}},
    ]
    rows = [m for m in server._history_to_messages(history) if m.get("role") == "tool"]
    assert rows[0]["step"] == step
    assert rows[0]["purpose_done"] == "Searched the web"
