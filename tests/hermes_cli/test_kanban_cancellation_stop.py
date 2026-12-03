"""Cancellation stays cancelled (beads-epic-runner, durability decision 2).

Cancelling a run card, including through the dashboard's Terminate, writes a durable stop before
the claim is released and keeps the failure count. No admission path re-dispatches the card until
the owner resumes it, including when the cancellation and a gateway restart happen together.
"""

from __future__ import annotations

import logging
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from agent import turn_finalizer
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_epic_runs as runs
from tests.hermes_cli.test_kanban_attempt_binding import _load_dashboard
from tests.hermes_cli.test_kanban_interruption_causes import _card, _end_cause, _restart, _start_dead_attempt

_LOCK = f"{kb._host_prefix()}cancel"


@pytest.fixture(autouse=True)
def _beads_healthy(monkeypatch):
    """These tests are not about Beads health: treat every run's Beads as healthy.
    (The real hook refuses a run card until its run has a healthy Beads check.)"""
    from hermes_cli import kanban_run_admission as _adm
    monkeypatch.setattr(_adm, "_DEFAULT_CHECKS_INSTALLED", True)
    monkeypatch.setitem(_adm._CHECKS, "beads_health", (_adm.BEADS_UNAVAILABLE, lambda conn, member: None))


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_HOME", str(home))
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    db_path = kb.kanban_db_path(board="default")
    kb._INITIALIZED_PATHS.discard(str(db_path.resolve()))
    kb.init_db()
    return home


@pytest.fixture
def conn(kanban_home):
    with kbc.connect() as c:
        yield c


@pytest.fixture
def owner_ledger(tmp_path):
    path = tmp_path / "owner-state.db"
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE session_admissions (target_session_id TEXT, request_id TEXT, "
                   "status TEXT, outcome TEXT)")
        db.commit()

    def settle(session_id, request_id, status="terminal", outcome="interrupted"):
        with closing(sqlite3.connect(path)) as db:
            db.execute("INSERT INTO session_admissions VALUES (?, ?, ?, ?)",
                       (session_id, request_id, status, outcome))
            db.commit()
    settle.path = path
    return settle


def _run_card(conn, title, *, failures=1, **kwargs) -> str:
    tid = _card(conn, title, failures=failures, **kwargs)
    run = runs.create_run(conn, epic_id=f"epic-{tid}")
    with kb.write_txn(conn):
        conn.execute("INSERT INTO epic_run_requirements (run_id, issue_id, task_id, created_at, updated_at) "
                     "VALUES (?, 'issue', ?, 0, 0)", (run, tid))
    return tid


def _terminate(run_id: int, reason: str = "stop it"):
    _mod, client = _load_dashboard()
    return client.post(f"/api/plugins/kanban/runs/{run_id}/terminate", json={"reason": reason})


def _assert_stopped(conn, tid: str, failures: int) -> None:
    """Stopped: blocked, unclaimed, count unchanged, and still so after every admission path ran."""
    for _ in range(2):
        task = kb.get_task(conn, tid)
        assert task.status == "blocked" and task.claim_lock is None and task.current_run_id is None
        assert task.consecutive_failures == failures
        result = kbd.DispatchResult()
        kbd._run_reclaim_phase(conn, result, stale_timeout_seconds=0, failure_limit=4, reconcile_orphans=True)
        assert tid not in [row["id"] for row in kbd._lane_rows(conn, "ready")]


def test_terminated_run_card_stays_stopped_with_its_count(conn):
    tid = _run_card(conn, "terminate me")
    run_id = kb.claim_task(conn, tid, claimer=_LOCK).current_run_id

    resp = _terminate(run_id)

    assert resp.status_code == 200
    _assert_stopped(conn, tid, failures=1)
    assert _end_cause(conn, run_id)["cause"] == "cancelled"
    stop = conn.execute("SELECT 1 FROM task_events WHERE task_id = ? AND run_id = ? AND kind = 'stop_requested'",
                        (tid, run_id)).fetchone()
    assert stop is not None
    # Only the owner's resume releases it.
    assert kb.unblock_task(conn, tid)
    assert kb.get_task(conn, tid).status == "ready"


def test_cancellation_coinciding_with_a_restart_stays_stopped(conn, owner_ledger, monkeypatch):
    """The stop is written, then the gateway restart lands before the claim is released: the crash
    sweep books the restarted attempt, reads the stop, and the card stays stopped."""
    tid = _run_card(conn, "stop during restart")
    run_id = _start_dead_attempt(conn, tid)
    _restart(conn, tid, run_id, owner_ledger)
    real_terminate = kb._terminate_reclaimed_worker

    def restart_lands_now(*args, **kwargs):
        with kbc.connect() as sweeper:  # the dispatcher's own connection (the endpoint runs in a thread)
            assert kbd.detect_crashed_workers(sweeper) == [tid]
        return real_terminate(*args, **kwargs)

    monkeypatch.setattr(kb, "_terminate_reclaimed_worker", restart_lands_now)

    resp = _terminate(run_id)

    assert resp.status_code == 200
    _assert_stopped(conn, tid, failures=1)
    assert _end_cause(conn, run_id)["cause"] == "cancelled"  # the stop outranks the restart


def test_cancellation_after_a_restart_released_the_attempt_still_stops_it(conn, owner_ledger):
    """The restart is booked first (free, back to ready); the Terminate aimed at that attempt still
    stops the card, because nothing has claimed it since."""
    tid = _run_card(conn, "restart then stop")
    run_id = _start_dead_attempt(conn, tid)
    _restart(conn, tid, run_id, owner_ledger)
    assert kbd.detect_crashed_workers(conn) == [tid]
    assert kb.get_task(conn, tid).status == "ready"

    resp = _terminate(run_id)

    assert resp.status_code == 200
    _assert_stopped(conn, tid, failures=1)


def test_a_late_finalizer_after_the_stop_does_not_requeue_or_charge(conn, monkeypatch):
    from hermes_cli import kanban_db_reclaim
    tid = _run_card(conn, "finalizer after stop")
    task = kb.claim_task(conn, tid, claimer=_LOCK)
    attempt = kb.AttemptBinding(task.current_run_id, _LOCK)
    assert kanban_db_reclaim._write_stop(conn, tid, attempt, "stop it")
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(task.current_run_id))
    monkeypatch.setenv("HERMES_KANBAN_CLAIM_LOCK", _LOCK)

    turn_finalizer._record_kanban_budget_exhausted(tid, 60, 60, logging.getLogger(__name__))

    _assert_stopped(conn, tid, failures=1)


def test_terminate_aimed_at_an_earlier_run_card_attempt_leaves_the_next_running(conn):
    tid = _run_card(conn, "late terminate")
    first = kb.claim_task(conn, tid, claimer=_LOCK).current_run_id
    assert kb.reclaim_task(conn, tid)  # the first attempt is cancelled ...
    assert kb.unblock_task(conn, tid)  # ... the owner resumes it, and a new attempt starts
    second = kb.claim_task(conn, tid, claimer=f"{_LOCK}-2")

    assert _terminate(first).status_code == 409

    task = kb.get_task(conn, tid)
    assert task.status == "running" and task.current_run_id == second.current_run_id


def test_ordinary_card_reclaim_still_requeues_with_a_fresh_budget(conn):
    tid = _card(conn, "ordinary", failures=1)
    kb.claim_task(conn, tid, claimer=_LOCK)
    assert kb.reclaim_task(conn, tid)
    task = kb.get_task(conn, tid)
    assert task.status == "ready" and task.consecutive_failures == 0
