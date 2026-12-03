"""Tests for the kanban worker turn-end stop guard."""

from __future__ import annotations

import pytest

from agent.kanban_stop import (
    build_kanban_stop_nudge,
    kanban_stop_nudge_enabled,
    session_called_kanban_terminal,
)


@pytest.fixture
def clear_kanban_env(monkeypatch):
    for var in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_STOP_NUDGE"):
        monkeypatch.delenv(var, raising=False)
    return monkeypatch


def test_env_can_disable(clear_kanban_env):
    clear_kanban_env.setenv("HERMES_KANBAN_TASK", "t_abc")
    clear_kanban_env.setenv("HERMES_KANBAN_STOP_NUDGE", "0")
    assert kanban_stop_nudge_enabled() is False
    assert build_kanban_stop_nudge(messages=[]) is None


def test_nudge_disabled_inside_delegated_child(clear_kanban_env):
    from agent.delegation_context import delegated_child_context

    clear_kanban_env.setenv("HERMES_KANBAN_TASK", "t_parent")

    assert kanban_stop_nudge_enabled() is True
    with delegated_child_context():
        assert kanban_stop_nudge_enabled() is False
        assert build_kanban_stop_nudge(messages=[]) is None
    assert kanban_stop_nudge_enabled() is True


def test_nudge_disabled_inside_non_dispatcher_context(clear_kanban_env):
    from agent.delegation_context import non_dispatcher_owned_context

    clear_kanban_env.setenv("HERMES_KANBAN_TASK", "t_parent")

    assert kanban_stop_nudge_enabled() is True
    with non_dispatcher_owned_context():
        assert kanban_stop_nudge_enabled() is False
        assert build_kanban_stop_nudge(messages=[]) is None
    assert kanban_stop_nudge_enabled() is True


def test_nudge_when_no_terminal_tool(clear_kanban_env):
    clear_kanban_env.setenv("HERMES_KANBAN_TASK", "t_46be8aa5")
    messages = [
        {"role": "user", "content": "work kanban task"},
        {
            "role": "assistant",
            "content": "Let me write the comprehensive recipe.",
            "tool_calls": [
                {
                    "id": "1",
                    "type": "function",
                    "function": {"name": "kanban_heartbeat", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "name": "kanban_heartbeat", "tool_call_id": "1", "content": "ok"},
    ]
    nudge = build_kanban_stop_nudge(messages=messages, attempts=0)
    assert nudge is not None
    assert "kanban_complete" in nudge
    assert "kanban_block" in nudge
    assert "t_46be8aa5" in nudge


def test_no_nudge_after_kanban_complete(clear_kanban_env):
    clear_kanban_env.setenv("HERMES_KANBAN_TASK", "t_abc")
    messages = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "1",
                    "type": "function",
                    "function": {"name": "kanban_complete", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "name": "kanban_complete", "tool_call_id": "1", "content": "done"},
    ]
    assert session_called_kanban_terminal(messages) is True
    assert build_kanban_stop_nudge(messages=messages) is None


# ── Integration: agent nudge + dispatcher bounded retry ──────────────
# These tests verify the two layers compose correctly: the agent-side
# nudge fires first (up to 2 attempts), and if the worker still exits
# without a terminal call, the dispatcher's bounded retry (streak of 3)
# handles it.  See also tests/hermes_cli/test_kanban_core_functionality.py
# for the dispatcher-side streak tests.


@pytest.mark.parametrize(
    "tool_name,who",
    [
        ("kanban_request_review", "build worker handing off for same-card review"),
        ("kanban_request_changes", "review agent sending the card back"),
        ("kanban_schedule", "worker parking the card on a timed wait"),
    ],
)
def test_no_nudge_after_handoff_tool(clear_kanban_env, tool_name, who):
    """Handoff tools end the worker's turn just like complete/block.

    Both move the card out of ``running``, and the worker is told to call
    them — goals.py's continuation/finalize prompts name
    ``kanban_request_review``; the force-loaded sdlc-review skill names
    ``kanban_request_changes``. Nudging afterwards asks a worker that did
    the right thing to close a card it must not close.
    """
    clear_kanban_env.setenv("HERMES_KANBAN_TASK", "t_handoff")
    messages = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "id": "1",
                    "type": "function",
                    "function": {"name": tool_name, "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "name": tool_name, "tool_call_id": "1", "content": "ok"},
    ]
    assert session_called_kanban_terminal(messages) is True, who
    assert build_kanban_stop_nudge(messages=messages) is None


def test_nudge_still_fires_for_non_terminal_kanban_tool(clear_kanban_env):
    """Widening the set must not swallow the case the guard exists for."""
    clear_kanban_env.setenv("HERMES_KANBAN_TASK", "t_abc")
    messages = [
        {
            "role": "assistant",
            "content": "Let me open the review next.",
            "tool_calls": [
                {
                    "id": "1",
                    "type": "function",
                    "function": {"name": "kanban_comment", "arguments": "{}"},
                }
            ],
        },
        {"role": "tool", "name": "kanban_comment", "tool_call_id": "1", "content": "ok"},
    ]
    assert session_called_kanban_terminal(messages) is False
    nudge = build_kanban_stop_nudge(messages=messages)
    assert nudge is not None
    # The nudge offers every worker exit, not just close-out; a card that must go
    # through review must never be steered to ``kanban_complete`` alone.
    assert "kanban_request_review" in nudge and "kanban_block" in nudge


def test_run_card_nudge_points_to_the_run_handoff(clear_kanban_env):
    """hermes-agent-dkt.17: a run card's worker is never told to call kanban_complete."""
    clear_kanban_env.setenv("HERMES_KANBAN_TASK", "t_run")
    clear_kanban_env.setenv("HERMES_EPIC_RUN_WORKER", "1")
    nudge = build_kanban_stop_nudge(messages=[])
    assert "epic_run_handoff" in nudge and "kanban_complete(" not in nudge
    handed_off = [{"role": "assistant", "tool_calls": [{"function": {"name": "epic_run_handoff"}}]}]
    assert session_called_kanban_terminal(handed_off)
    assert build_kanban_stop_nudge(messages=handed_off) is None


def test_ordinary_card_nudge_is_unchanged(clear_kanban_env):
    clear_kanban_env.setenv("HERMES_KANBAN_TASK", "t_plain")
    clear_kanban_env.delenv("HERMES_EPIC_RUN_WORKER", raising=False)
    clear_kanban_env.setenv("HERMES_KANBAN_DB", "/nonexistent/kanban.db")
    nudge = build_kanban_stop_nudge(messages=[])
    assert "kanban_complete(summary=" in nudge and "epic_run_handoff" not in nudge


def test_run_card_status_line_names_the_run_handoff(clear_kanban_env):
    """hermes-agent-dkt.56: the diagnostic shown when the nudge fires names epic_run_handoff for a
    run card, not the kanban_complete it is refused."""
    from agent.kanban_stop import kanban_stop_status_line

    clear_kanban_env.setenv("HERMES_KANBAN_TASK", "t_run")
    clear_kanban_env.setenv("HERMES_EPIC_RUN_WORKER", "1")
    line = kanban_stop_status_line()
    assert "epic_run_handoff" in line and "kanban_complete" not in line


def test_ordinary_card_status_line_is_unchanged(clear_kanban_env):
    from agent.kanban_stop import kanban_stop_status_line

    clear_kanban_env.setenv("HERMES_KANBAN_TASK", "t_plain")
    clear_kanban_env.delenv("HERMES_EPIC_RUN_WORKER", raising=False)
    clear_kanban_env.setenv("HERMES_KANBAN_DB", "/nonexistent/kanban.db")
    assert kanban_stop_status_line() == (
        "⚠️ Kanban worker tried to exit without a terminal board call "
        "(kanban_complete/kanban_request_review/kanban_block) — nudging to finish")


@pytest.mark.parametrize("run_card", [True, False])
def test_stop_gate_emits_the_status_line_for_the_card(clear_kanban_env, run_card):
    """The turn-stop gate shows the run-card status for a run card and the old one otherwise."""
    from types import SimpleNamespace

    from agent.turn_stop_gates import apply_stop_gates

    clear_kanban_env.setenv("HERMES_VERIFY_ON_STOP", "0")
    clear_kanban_env.setenv("HERMES_KANBAN_TASK", "t_gate")
    clear_kanban_env.setenv("HERMES_KANBAN_DB", "/nonexistent/kanban.db")
    if run_card:
        clear_kanban_env.setenv("HERMES_EPIC_RUN_WORKER", "1")
    else:
        clear_kanban_env.delenv("HERMES_EPIC_RUN_WORKER", raising=False)
    shown = []
    agent = SimpleNamespace(session_id="S", _turn_file_mutation_paths=set(), _lsp_turn_end_notes=99,
                            _emit_diagnostic_status=shown.append,
                            _interim_content_was_streamed=lambda _t: False)
    verdict = apply_stop_gates(agent, {"role": "assistant", "content": "done"}, final_response="done",
                               messages=[], conversation_history=[], pending_verification_response=None,
                               pending_verification_response_previewed=False)
    assert verdict.continue_turn is True
    (line,) = shown
    if run_card:
        assert "epic_run_handoff" in line and "kanban_complete" not in line
    else:
        assert "kanban_complete/kanban_request_review/kanban_block" in line
