"""Terminal writes are bound to their attempt (beads-epic-runner, durability decision 1).

Every write that ends, charges, stops or releases an attempt carries the attempt's run id and
claim and compares them in its own transaction, so a late write from an earlier attempt A does
nothing to the attempt B that claimed the card after it. Each test drives the real code path:
the worker's iteration finalizer, the dashboard's Terminate endpoint, and the dispatcher's
timeout, crash and stale-claim sweeps, with B started at the point where A's write would land.
"""

from __future__ import annotations

import importlib.util
import logging
import subprocess
import sys
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agent import turn_finalizer
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli.kanban_attempt import AttemptBinding, bound_attempt_txn

_HOST = kb._host_prefix()
_LOCK_A = f"{_HOST}attempt-A"
_LOCK_B = f"{_HOST}attempt-B"


def _no_signal(*_args):
    return None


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
def b_worker():
    """A real live process standing in for attempt B's worker: B "keeps running" literally."""
    proc = subprocess.Popen(["sleep", "60"])
    try:
        yield proc
    finally:
        proc.kill()
        proc.wait()


def _dead_pid() -> int:
    proc = subprocess.Popen(["true"])
    proc.wait()
    return proc.pid


def _start(conn, tid: str, lock: str) -> AttemptBinding:
    task = kb.claim_task(conn, tid, claimer=lock)
    assert task is not None
    return AttemptBinding(task.current_run_id, lock)


def _start_b(conn, tid: str, worker_pid: int | None = None, *, failures: int = 1,
             max_retries: int | None = None) -> AttemptBinding:
    """Claim attempt B and give it a failure count, so any charge from A would show on it."""
    b = _start(conn, tid, _LOCK_B)
    if worker_pid is not None:
        kbd._set_worker_pid(conn, tid, worker_pid, run_id=b.run_id, claim_lock=_LOCK_B)
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET consecutive_failures = ?, max_retries = ? WHERE id = ?",
                     (failures, max_retries, tid))
    return b


def _snapshot(conn, tid: str, b: AttemptBinding) -> dict:
    task = conn.execute(
        "SELECT status, claim_lock, current_run_id, consecutive_failures, worker_pid FROM tasks WHERE id = ?",
        (tid,),
    ).fetchone()
    run = conn.execute("SELECT status, ended_at, outcome FROM task_runs WHERE id = ?", (b.run_id,)).fetchone()
    return {**dict(task), **{f"run_{k}": run[k] for k in run.keys()}}


def _assert_b_unchanged(conn, tid: str, b: AttemptBinding, before: dict) -> None:
    after = _snapshot(conn, tid, b)
    assert after == before
    assert after["status"] == "running"
    assert after["claim_lock"] == _LOCK_B
    assert after["current_run_id"] == b.run_id
    assert after["run_ended_at"] is None


def _load_dashboard():
    plugin_file = Path(__file__).resolve().parents[2] / "plugins" / "kanban" / "dashboard" / "plugin_api.py"
    spec = importlib.util.spec_from_file_location("hermes_kanban_plugin_attempt_binding_test", plugin_file)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    app = FastAPI()
    app.include_router(mod.router, prefix="/api/plugins/kanban")
    return mod, TestClient(app)


def test_late_finalizer_and_terminate_for_attempt_a_leave_attempt_b_unchanged(conn, monkeypatch, b_worker):
    """The bead's acceptance check: A's iteration finalizer and a Terminate aimed at A both
    arrive after B has started. B's status, claim, run and failure count are unchanged, and
    B's worker is still running."""
    tid = kb.create_task(conn, title="late writes", assignee="worker")
    a = _start(conn, tid, _LOCK_A)
    # A's worker env, exactly as the dispatcher pins it at spawn.
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(a.run_id))
    monkeypatch.setenv("HERMES_KANBAN_CLAIM_LOCK", a.claim_lock)
    # A loses the card (operator reclaim) and B claims it.
    assert kb.reclaim_task(conn, tid, signal_fn=_no_signal)
    b = _start_b(conn, tid, b_worker.pid)
    before = _snapshot(conn, tid, b)

    # A's iteration-exhaustion finalizer (agent/turn_finalizer.py) lands now.
    turn_finalizer._record_kanban_budget_exhausted(tid, 60, 60, logging.getLogger(__name__))
    _assert_b_unchanged(conn, tid, b, before)

    # A Terminate aimed at A's run lands now, through the dashboard endpoint.
    _mod, client = _load_dashboard()
    resp = client.post(f"/api/plugins/kanban/runs/{a.run_id}/terminate", json={"reason": "stop A"})
    assert resp.status_code == 409
    _assert_b_unchanged(conn, tid, b, before)
    assert b_worker.poll() is None


def test_terminate_aimed_at_a_racing_b_start_does_not_reclaim_b(conn, monkeypatch, b_worker):
    """The Terminate read A's run while A was live; B claimed the card before the reclaim ran.
    The reclaim must neither release B nor signal B's worker."""
    tid = kb.create_task(conn, title="terminate race", assignee="worker")
    a = _start(conn, tid, _LOCK_A)
    mod, client = _load_dashboard()
    real_require_run = mod._require_run
    started = {}

    def require_run_then_b_starts(c, run_id):
        run = real_require_run(c, run_id)  # A is still live here
        assert kb.reclaim_task(c, tid, signal_fn=_no_signal)
        started["b"] = _start_b(c, tid, b_worker.pid)
        started["before"] = _snapshot(c, tid, started["b"])
        return run

    monkeypatch.setattr(mod, "_require_run", require_run_then_b_starts)
    resp = client.post(f"/api/plugins/kanban/runs/{a.run_id}/terminate", json={"reason": "stop A"})

    assert resp.status_code == 409
    _assert_b_unchanged(conn, tid, started["b"], started["before"])
    assert b_worker.poll() is None


def test_terminate_aimed_at_the_live_attempt_still_reclaims_it(conn, monkeypatch):
    """No behaviour change for the current attempt: Terminate on the live run reclaims it."""
    tid = kb.create_task(conn, title="terminate live", assignee="worker")
    a = _start(conn, tid, _LOCK_A)
    _mod, client = _load_dashboard()
    resp = client.post(f"/api/plugins/kanban/runs/{a.run_id}/terminate", json={"reason": "stop"})
    assert resp.status_code == 200
    task = kb.get_task(conn, tid)
    assert task.status == "ready" and task.claim_lock is None and task.current_run_id is None
    assert kb.get_run(conn, a.run_id).outcome == "reclaimed"


def test_finalizer_for_the_live_attempt_still_ends_it(conn, monkeypatch):
    """No behaviour change for the current attempt: its own finalizer ends and charges it."""
    tid = kb.create_task(conn, title="finalizer live", assignee="worker")
    a = _start(conn, tid, _LOCK_A)
    monkeypatch.setenv("HERMES_KANBAN_TASK", tid)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(a.run_id))
    monkeypatch.setenv("HERMES_KANBAN_CLAIM_LOCK", a.claim_lock)

    turn_finalizer._record_kanban_budget_exhausted(tid, 60, 60, logging.getLogger(__name__))

    task = kb.get_task(conn, tid)
    assert task.status == "ready" and task.claim_lock is None
    assert task.consecutive_failures == 1
    assert kb.get_run(conn, a.run_id).outcome == "timed_out"


def _age_attempt(conn, tid: str, pid: int) -> None:
    """Make the live attempt look dead, past its runtime and past its claim TTL."""
    kbd._set_worker_pid(conn, tid, pid)
    old = int(time.time()) - 3600
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET started_at = ?, claim_expires = ? WHERE id = ?", (old, old, tid))
        conn.execute("UPDATE task_runs SET started_at = ? WHERE id = "
                     "(SELECT current_run_id FROM tasks WHERE id = ?)", (old, tid))


def _b_starts_before_charge(conn, tid, monkeypatch, module, b_worker):
    """Wrap ``_record_task_failure`` in ``module`` so B claims the card in the gap between the
    sweep's release transaction and its charge transaction. B sits one failure below its
    ``max_retries``: an unbound charge would both count against B and park it ``blocked``."""
    real = module._record_task_failure
    started = {}

    def b_starts_then_charge(*args, **kwargs):
        if "b" not in started:
            started["b"] = _start_b(conn, tid, b_worker.pid, failures=1, max_retries=2)
            started["before"] = _snapshot(conn, tid, started["b"])
        return real(*args, **kwargs)

    monkeypatch.setattr(module, "_record_task_failure", b_starts_then_charge)
    return started


def test_timeout_charge_for_a_does_not_land_on_b(conn, monkeypatch, b_worker):
    tid = kb.create_task(conn, title="timeout", assignee="worker", max_runtime_seconds=1)
    a = _start(conn, tid, _LOCK_A)
    _age_attempt(conn, tid, _dead_pid())
    started = _b_starts_before_charge(conn, tid, monkeypatch, kbd, b_worker)

    assert kbd.enforce_max_runtime(conn, signal_fn=_no_signal) == [tid]

    assert kb.get_run(conn, a.run_id).outcome == "timed_out"
    _assert_b_unchanged(conn, tid, started["b"], started["before"])


def test_stale_claim_charge_for_a_does_not_land_on_b(conn, monkeypatch, b_worker):
    tid = kb.create_task(conn, title="stale claim", assignee="worker")
    a = _start(conn, tid, _LOCK_A)
    _age_attempt(conn, tid, _dead_pid())
    started = _b_starts_before_charge(conn, tid, monkeypatch, kb, b_worker)

    assert kb.release_stale_claims(conn, signal_fn=_no_signal) == 1

    assert kb.get_run(conn, a.run_id).outcome == "reclaimed"
    _assert_b_unchanged(conn, tid, started["b"], started["before"])


def test_crash_charge_for_a_does_not_land_on_b(conn, monkeypatch, b_worker):
    tid = kb.create_task(conn, title="crash", assignee="worker")
    a = _start(conn, tid, _LOCK_A)
    _age_attempt(conn, tid, _dead_pid())
    started = _b_starts_before_charge(conn, tid, monkeypatch, kbd, b_worker)

    assert kbd.detect_crashed_workers(conn) == [tid]

    assert kb.get_run(conn, a.run_id).ended_at is not None
    _assert_b_unchanged(conn, tid, started["b"], started["before"])


def test_crash_charge_for_the_released_attempt_still_counts(conn):
    """No behaviour change for the current attempt: nothing claimed in between, so it is charged."""
    tid = kb.create_task(conn, title="crash counts", assignee="worker")
    _start(conn, tid, _LOCK_A)
    _age_attempt(conn, tid, _dead_pid())

    assert kbd.detect_crashed_workers(conn) == [tid]

    assert kb.get_task(conn, tid).consecutive_failures == 1


def test_bound_attempt_txn_is_the_run_step_hook(conn):
    """The hook the run step uses for its own writes: True only for the attempt holding the card."""
    tid = kb.create_task(conn, title="hook", assignee="worker")
    a = _start(conn, tid, _LOCK_A)
    with bound_attempt_txn(conn, tid, a) as live:
        assert live is True
    assert kb.reclaim_task(conn, tid, signal_fn=_no_signal)
    b = _start(conn, tid, _LOCK_B)
    with bound_attempt_txn(conn, tid, a) as live:
        assert live is False
    with bound_attempt_txn(conn, tid, AttemptBinding(b.run_id, _LOCK_A)) as live:
        assert live is False  # right run, wrong claim
    with bound_attempt_txn(conn, tid, b) as live:
        assert live is True
