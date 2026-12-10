"""Run cards and their delegated children never create or complete cards (hermes-agent-dkt.16).

Spec: beads-epic-runner, requirement "Workers report discoveries instead of
creating cards" (scenario "A worker tries to create a card"); design Decision 6,
"Run cards do not call kanban_complete". Ordinary cards are the control.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hermes_cli.kanban_run_cards import RUN_HANDOFF_TOOL


@pytest.fixture(autouse=True)
def _beads_healthy(monkeypatch):
    """These tests are not about Beads health: treat every run's Beads as healthy.
    (The real hook refuses a run card until its run has a healthy Beads check.)"""
    from hermes_cli import kanban_run_admission as _adm
    monkeypatch.setattr(_adm, "_DEFAULT_CHECKS_INSTALLED", True)
    monkeypatch.setitem(_adm._CHECKS, "beads_health", (_adm.BEADS_UNAVAILABLE, lambda conn, member: None))


@pytest.fixture
def board(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_PROFILE", "run-worker")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for var in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_DB", "HERMES_KANBAN_RUN_ID",
                "HERMES_SESSION_ID", "HERMES_DELEGATED_CHILD_CONTEXT"):
        monkeypatch.delenv(var, raising=False)
    from hermes_cli import kanban_db as kb
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    return kb


def _claimed_card(kb, monkeypatch, *, run_card: bool) -> str:
    """A running card whose worker env is pinned, as the dispatcher would spawn it."""
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli import kanban_epic_runs as runs
    from hermes_cli import kanban_run_cards as rc

    with kbc.connect_closing() as conn:
        if run_card:
            run_id = runs.create_run(conn, epic_id="bd-epic")
            with kb.write_txn(conn):
                conn.execute(
                    "INSERT INTO epic_run_requirements (run_id, issue_id, created_at, updated_at) "
                    "VALUES (?, 'bd-1', 1, 1)", (run_id,))
            tid = rc.create_run_card(conn, run_id=run_id, issue_id="bd-1", title="Do bd-1",
                                     assignee="run-worker")
        else:
            tid = kb.create_task(conn, title="ordinary", assignee="run-worker")
        kb.claim_task(conn, tid)
        run = kb._current_run_id(conn, tid)
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(run))
    return tid


def _create(**extra):
    from tools import kanban_tools as kt
    return json.loads(kt._handle_create({"title": "follow-up", "assignee": "run-worker", **extra}))


def _complete(**extra):
    from tools import kanban_tools as kt
    return json.loads(kt._handle_complete({"summary": "done", **extra}))


def _state(kb):
    from hermes_cli import kanban_db_connect as kbc
    with kbc.connect_closing() as conn:
        tasks = conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0]
        statuses = dict(conn.execute("SELECT id, status FROM tasks").fetchall())
    return tasks, statuses


def test_run_worker_is_refused_both_calls_with_a_pointer_to_the_handoff(board, monkeypatch):
    tid = _claimed_card(board, monkeypatch, run_card=True)
    before = _state(board)

    created = _create(parents=[tid])
    completed = _complete()

    for result in (created, completed):
        assert "error" in result, result
        assert RUN_HANDOFF_TOOL in result["error"]
        assert "refused" in result["error"]
    assert _state(board) == before
    assert before[1][tid] == "running"


def test_delegated_child_of_a_run_worker_is_refused_both_calls(board, monkeypatch):
    from agent.delegation_context import delegated_child_context

    tid = _claimed_card(board, monkeypatch, run_card=True)
    before = _state(board)
    with delegated_child_context():
        created = _create()
        completed = _complete(task_id=tid)
    for result in (created, completed):
        assert "error" in result, result
        assert f"runs under run card {tid}" in result["error"]
        assert RUN_HANDOFF_TOOL in result["error"]
    assert _state(board) == before


def test_spawned_descendant_of_a_run_worker_is_refused_both_calls(board, monkeypatch):
    """A delegated child in its own process has the worker identity scrubbed but keeps the
    descendant marker, so it is refused as any delegate child."""
    from agent.delegation_context import scrub_kanban_env

    tid = _claimed_card(board, monkeypatch, run_card=True)
    before = _state(board)
    import os
    child_env = scrub_kanban_env(dict(os.environ))
    for var in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID"):
        monkeypatch.delenv(var)
    monkeypatch.setenv("HERMES_DELEGATED_CHILD_CONTEXT", child_env["HERMES_DELEGATED_CHILD_CONTEXT"])
    for result in (_create(), _complete(task_id=tid)):
        assert "error" in result, result
        assert "refused" in result["error"]
    assert _state(board) == before


def test_kanban_complete_aimed_at_a_run_card_is_refused_for_any_caller(board, monkeypatch):
    tid = _claimed_card(board, monkeypatch, run_card=True)
    for var in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID"):
        monkeypatch.delenv(var)
    result = _complete(task_id=tid)
    assert "error" in result and RUN_HANDOFF_TOOL in result["error"], result
    assert _state(board)[1][tid] == "running"


def test_ordinary_card_is_unaffected(board, monkeypatch):
    tid = _claimed_card(board, monkeypatch, run_card=False)

    created = _create(parents=[tid])
    assert created.get("ok"), created
    completed = _complete(created_cards=[created["task_id"]])
    assert completed.get("ok"), completed
    assert _state(board)[1][tid] == "done"


def test_scope_refusal_points_a_run_card_to_the_handoff_not_kanban_create(board, monkeypatch):
    """hermes-agent-dkt.17: the cross-task refusal no longer suggests kanban_create to a run card."""
    from tools import kanban_tools as kt
    for run_card in (True, False):
        tid = _claimed_card(board, monkeypatch, run_card=run_card)
        with pytest.raises(kt._Reject) as refused:
            kt._enforce_worker_task_ownership("t_someone_else")
        message = str(refused.value)
        if run_card:
            assert "kanban_create" not in message and RUN_HANDOFF_TOOL in message and tid in message
        else:
            assert "kanban_create to spawn follow-up work" in message
