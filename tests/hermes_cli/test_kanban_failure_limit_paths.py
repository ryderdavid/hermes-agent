"""The configured failure limit applies when a card has no override (beads-epic-runner,
durability decision 3).

The crash, timeout and iteration-exhaustion paths pass ``kanban.failure_limit``; a card's own
``max_retries`` keeps winning. Each test drives the real path: the dispatcher's reclaim phase
(crash sweep and runtime limit), a direct sweep call that reads the config itself, and the
worker's iteration finalizer.
"""

from __future__ import annotations

import logging
import subprocess
import time
from pathlib import Path

import pytest

from agent import turn_finalizer
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd

_LOCK = f"{kb._host_prefix()}limit"


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    (home / "config.yaml").write_text("kanban:\n  failure_limit: 4\n", encoding="utf-8")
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


def _dead_pid() -> int:
    proc = subprocess.Popen(["true"])
    proc.wait()
    return proc.pid


def _start_dead_attempt(conn, tid: str) -> int:
    """Claim the card and give the attempt a dead worker started an hour ago (claim TTL still
    valid, so only the crash sweep or the runtime limit can end it)."""
    task = kb.claim_task(conn, tid, claimer=_LOCK)
    assert task is not None
    kbd._set_worker_pid(conn, tid, _dead_pid())
    old = int(time.time()) - 3600
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET started_at = ? WHERE id = ?", (old, tid))
        conn.execute("UPDATE task_runs SET started_at = ? WHERE id = ?", (old, task.current_run_id))
    return task.current_run_id


def _reclaim_phase(conn, failure_limit: int) -> kbd.DispatchResult:
    result = kbd.DispatchResult()
    kbd._run_reclaim_phase(conn, result, stale_timeout_seconds=0, failure_limit=failure_limit,
                           reconcile_orphans=False)
    return result


def _no_signal(*_args):
    return None


def _gave_up(conn, tid: str) -> bool:
    return conn.execute("SELECT 1 FROM task_events WHERE task_id = ? AND kind = 'gave_up'",
                        (tid,)).fetchone() is not None


def test_configured_failure_limit_reads_kanban_config(kanban_home):
    assert kbd.configured_failure_limit() == 4
    (kanban_home / "config.yaml").write_text("kanban:\n  failure_limit: 0\n", encoding="utf-8")
    assert kbd.configured_failure_limit() == kbd.DEFAULT_FAILURE_LIMIT


def test_second_crash_retries_under_dispatcher_limit_4(conn):
    tid = kb.create_task(conn, title="crash twice", assignee="worker")
    for expected in (1, 2):
        _start_dead_attempt(conn, tid)
        result = _reclaim_phase(conn, failure_limit=4)
        assert tid in result.crashed
        task = kb.get_task(conn, tid)
        assert task.consecutive_failures == expected
        assert task.status == "ready", f"crash {expected} must retry, not block"
        # Not blocked and then promoted back by ``recompute_ready``: the breaker never tripped.
        assert tid not in result.auto_blocked and not _gave_up(conn, tid)


def test_second_crash_retries_when_the_sweep_reads_the_config(conn):
    """A sweep called without a dispatcher limit uses ``kanban.failure_limit`` (4), not the default 2."""
    tid = kb.create_task(conn, title="crash twice, config", assignee="worker")
    for expected in (1, 2):
        _start_dead_attempt(conn, tid)
        assert kbd.detect_crashed_workers(conn) == [tid]
        assert kb.get_task(conn, tid).status == "ready"
        assert kb.get_task(conn, tid).consecutive_failures == expected


def test_second_timeout_retries_under_limit_4(conn):
    tid = kb.create_task(conn, title="timeout twice", assignee="worker", max_runtime_seconds=1)
    for expected in (1, 2):
        _start_dead_attempt(conn, tid)
        assert kbd.enforce_max_runtime(conn, signal_fn=_no_signal, failure_limit=4) == [tid]
        task = kb.get_task(conn, tid)
        assert task.consecutive_failures == expected
        assert task.status == "ready", f"timeout {expected} must retry, not block"


def test_second_timeout_retries_when_the_sweep_reads_the_config(conn):
    tid = kb.create_task(conn, title="timeout twice, config", assignee="worker", max_runtime_seconds=1)
    for expected in (1, 2):
        _start_dead_attempt(conn, tid)
        assert kbd.enforce_max_runtime(conn, signal_fn=_no_signal) == [tid]
        assert kb.get_task(conn, tid).status == "ready"
        assert kb.get_task(conn, tid).consecutive_failures == expected


def test_second_iteration_exhaustion_retries_under_limit_4(conn, monkeypatch):
    tid = kb.create_task(conn, title="exhaust twice", assignee="worker")
    for expected in (1, 2):
        task = kb.claim_task(conn, tid, claimer=_LOCK)
        monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
        monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(task.current_run_id))
        monkeypatch.setenv("HERMES_KANBAN_CLAIM_LOCK", _LOCK)
        turn_finalizer._record_kanban_budget_exhausted(tid, 60, 60, logging.getLogger(__name__))
        task = kb.get_task(conn, tid)
        assert task.consecutive_failures == expected
        assert task.status == "ready", f"exhaustion {expected} must retry, not block"


def test_card_max_retries_1_blocks_on_the_first_crash(conn):
    """The card's override wins over the configured limit of 4."""
    tid = kb.create_task(conn, title="override", assignee="worker", max_retries=1)
    _start_dead_attempt(conn, tid)
    result = _reclaim_phase(conn, failure_limit=4)
    task = kb.get_task(conn, tid)
    assert task.status == "blocked"
    assert task.consecutive_failures == 1
    assert tid in result.auto_blocked
