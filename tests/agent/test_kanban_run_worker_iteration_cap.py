"""A looping run worker stops at its model-call cap, and the attempt ends charged (hermes-agent-dkt.76).

Imports ``run_agent`` (the managed worker and a real agent loop), so it runs in a standalone clone
(the worktree's git directory trips ``tests/home_io_guard.py``).

The cap is the attempt's frozen ``max_iterations`` (``gateway.session_kanban.worker_max_iterations``),
not the profile's chat ``agent.max_turns``. Hitting it ends the attempt through the existing
iteration-exhaustion path: ``timed_out``, charged against the breaker with the configured
``kanban.failure_limit`` (Durability Decisions 1 and 3), with an owner-facing reason that names it.
"""

from __future__ import annotations

import json
import os
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_epic_runs as runs
from hermes_cli import kanban_epic_snapshot as snap
from tests.gateway.test_kanban_run_route_context import _run_card
from tests.gateway.test_kanban_run_worker_policy import CONFIG, _build, kanban_home
from tests.gateway.test_managed_turn_contract import assignment
from tests.gateway.test_managed_worker_route_key import _execute

pytestmark = pytest.mark.usefixtures("epic_beads_healthy")

CAP = 5
SAFETY = 40  # an uncapped loop is stopped here, failing the test instead of hanging it


def _config(cap):
    return {**CONFIG, "kanban": {**CONFIG["kanban"], "run_worker": {"max_iterations": cap}}}


def _tool_call(n):
    call = SimpleNamespace(id=f"call_{n}", type="function", function=SimpleNamespace(
        name="write_file", arguments=json.dumps({"path": f"loop{n}.txt", "content": f"round {n}\n"})))
    message = SimpleNamespace(content="", tool_calls=[call], reasoning_content=None, reasoning=None)
    return SimpleNamespace(choices=[SimpleNamespace(index=0, message=message, finish_reason="tool_calls")],
                           usage=SimpleNamespace(prompt_tokens=5, completion_tokens=3, total_tokens=8),
                           id="looping", model="looping")


def _pin_attempt(monkeypatch, task):
    for name, value in (("HERMES_KANBAN_TASK", task.id), ("HERMES_KANBAN_RUN_ID", str(task.current_run_id)),
                        ("HERMES_KANBAN_CLAIM_LOCK", task.claim_lock), ("HERMES_KANBAN_DB", str(kb.kanban_db_path())),
                        ("HERMES_EPIC_RUN_WORKER", "1")):
        monkeypatch.setenv(name, value)


def _looping_attempt(frame, workspace, monkeypatch):
    """One attempt of a worker whose model never stops calling tools, built with the cap the
    managed worker would give it (``agent.max_turns`` itself is unlimited)."""
    import run_agent
    from gateway.session_kanban import worker_max_iterations
    from hermes_cli.config import resolve_turn_limit
    agent = run_agent.AIAgent(
        model="m", provider="custom", base_url="http://127.0.0.1:9/v1", api_key="looping-fixture-key",
        api_mode="chat_completions", quiet_mode=True, skip_context_files=True, skip_memory=True,
        enabled_toolsets=["file"], max_iterations=worker_max_iterations(frame, resolve_turn_limit(None)))
    agent._persist_session = lambda messages, history=None: None
    agent._save_trajectory = lambda *a, **k: None
    agent._handle_max_iterations = lambda messages, api_call_count: "ran out of model calls"
    calls = []

    def respond(api_kwargs, *_a, **_k):
        calls.append(api_kwargs)
        if len(calls) > SAFETY:
            raise RuntimeError("the worker was not capped")
        return _tool_call(len(calls))
    agent._interruptible_api_call = respond
    agent._interruptible_streaming_api_call = lambda api_kwargs, on_first_delta=None: respond(api_kwargs)
    monkeypatch.chdir(workspace)
    result = agent.run_conversation("work kanban task", task_id="looping-attempt")
    return result, len(calls)


def test_a_looping_run_worker_stops_at_the_cap_and_the_attempt_is_charged(tmp_path, kanban_home, monkeypatch):
    from hermes_cli.kanban_run_incomplete import block_cause
    from hermes_cli.kanban_run_issue_status import PARKED, WAITING, issue_phases
    task, profile, shot = _run_card(tmp_path, kanban_home, "m", "custom")
    try:
        frame = {"policy": {"kanban_json": _build(task, profile, _config(CAP)).kanban_json, "source": "kanban"}}
        reason = f"stopped after {CAP} model calls without a handoff"

        _pin_attempt(monkeypatch, task)
        result, calls = _looping_attempt(frame, task.workspace_path, monkeypatch)
        assert calls == CAP
        assert result["turn_exit_reason"] == f"max_iterations_reached({CAP}/{CAP})"
        assert result["completed"] is False and not result["failed"]
        with kbc.connect_closing() as conn:
            card = kb.get_task(conn, task.id)
            run = conn.execute("SELECT outcome, error FROM task_runs WHERE id = ?", (task.current_run_id,)).fetchone()
            assert (run["outcome"], run["error"]) == ("timed_out", reason)
            # Charged: the breaker counts it (kanban.failure_limit, default 2), so the card retries.
            assert (card.status, card.consecutive_failures, card.claim_lock) == ("ready", 1, None)
            run_id = conn.execute("SELECT run_id FROM epic_run_requirements WHERE task_id = ?",
                                  (task.id,)).fetchone()[0]
            phase = issue_phases(conn, run_id)[0]
            assert phase["phase"] == WAITING and f"attempt 1 {reason}" in phase["detail"]

            second = kb.claim_task(conn, task.id)
            assert second is not None
        _pin_attempt(monkeypatch, second)
        _result, calls = _looping_attempt(frame, task.workspace_path, monkeypatch)
        assert calls == CAP
        with kbc.connect_closing() as conn:
            card = kb.get_task(conn, task.id)
            assert (card.status, card.consecutive_failures) == ("blocked", 2)
            cause = block_cause(conn, task.id)
            assert cause["parked"] and f"last error: {reason}" in cause["why"]
            assert issue_phases(conn, run_id)[0]["phase"] == PARKED
    finally:
        snap._unseal(shot.path)


def test_the_finalizer_keeps_its_wording_for_an_ordinary_card(tmp_path, kanban_home, monkeypatch):
    from agent.turn_finalizer import _record_kanban_budget_exhausted
    import logging
    with kbc.connect_closing() as conn:
        tid = kb.create_task(conn, title="t", assignee="elias")
        task = kb.claim_task(conn, tid)
    _pin_attempt(monkeypatch, task)
    monkeypatch.delenv("HERMES_EPIC_RUN_WORKER")
    _record_kanban_budget_exhausted(task.id, 3, 3, logging.getLogger(__name__))
    with kbc.connect_closing() as conn:
        error = conn.execute("SELECT error FROM task_runs WHERE id = ?", (task.current_run_id,)).fetchone()[0]
    assert error.startswith("Iteration budget exhausted (3/3)")


# ---- the managed worker builds its agent with the frozen cap ------------------------------------

def _worker_frame(tmp_path, monkeypatch, *, max_turns, kanban=None):
    frame, _ = assignment(tmp_path, monkeypatch)
    config = json.loads(frame["policy"]["config_json"])
    config.setdefault("agent", {})["max_turns"] = max_turns
    policy = {**frame["policy"], "config_json": json.dumps(config)}
    if kanban is not None:
        policy["kanban_json"] = json.dumps(kanban)
        from gateway import session_kanban
        monkeypatch.setattr(session_kanban, "bind_worker_context", lambda frame: None)
        monkeypatch.setattr(session_kanban, "run_worker_turns",
                            lambda agent, frame, history: agent.run_conversation(frame["text"]))
    return {**frame, "policy": policy}


def test_a_run_workers_agent_gets_the_frozen_cap_not_the_chat_cap(tmp_path, monkeypatch):
    frame = _worker_frame(tmp_path, monkeypatch, max_turns="unlimited",
                          kanban={"run_worker": {"attempt_dir": "x"}, "max_iterations": 7})
    assert _execute(frame, monkeypatch)["max_iterations"] == 7


@pytest.mark.parametrize("kanban", [None, {"max_iterations": 7}], ids=["chat", "ordinary-card"])
def test_chats_and_ordinary_cards_keep_agent_max_turns(tmp_path, monkeypatch, kanban):
    frame = _worker_frame(tmp_path, monkeypatch, max_turns=90, kanban=kanban)
    assert _execute(frame, monkeypatch)["max_iterations"] == 90
