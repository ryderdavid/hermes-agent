"""A card attempt lost across its owner's restart is a confirmed restart, end to end
(beads-epic-runner, durability decision 1).

The real owner admits the card (``run_task``), a new owner epoch boots on the same store and runs
the real boot recovery, and the dispatcher's crash sweep then books the attempt. The owner's
captured restart cause on the attempt's own admission makes the end free: a card with one prior
failure keeps a count of one. A restart that does not capture the cause leaves it charged.
"""
import asyncio
import json
import subprocess
import time
from contextlib import closing

import pytest

# ``kanban_owner`` is a fixture: imported so pytest registers it here, requested by name below.
from tests.gateway.test_kanban_finite_admission import _CONFIG, _lose_across_restart, kanban_owner


@pytest.fixture(autouse=True)
def _no_update_recovery_at_gateway_import(monkeypatch):
    """``kanban_owner`` imports ``gateway.run``, whose bootstrap stats the checkout's git dir for an
    interrupted ``hermes update``. In a linked worktree that git dir sits under the real Hermes home,
    which the home I/O guard (rightly) refuses; no update is in flight during a test."""
    monkeypatch.setattr('hermes_cli._early_recovery.restore_interrupted_pull', lambda *a, **k: False)


def _dead_pid() -> int:
    proc = subprocess.Popen(['true'])
    proc.wait()
    return proc.pid


def _prepare_dead_attempt(params):
    """The attempt has one prior failure and its worker has died."""
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_dispatch as kbd
    from hermes_cli.kanban_db_connect import connect
    with closing(connect(board='owned')) as conn:
        kbd._set_worker_pid(conn, params['task_id'], _dead_pid(), run_id=params['run_id'])
        old = int(time.time()) - 3600
        with kb.write_txn(conn):
            conn.execute('UPDATE tasks SET consecutive_failures = 1, started_at = ? WHERE id = ?',
                         (old, params['task_id']))
            conn.execute('UPDATE task_runs SET started_at = ? WHERE id = ?', (old, params['run_id']))


def _sweep_events(params):
    from hermes_cli.kanban_db_connect import connect
    with closing(connect(board='owned')) as conn:
        return conn.execute("SELECT payload FROM task_events WHERE task_id = ? AND run_id = ? "
                            "AND kind = 'restart_interrupted'", (params['task_id'], params['run_id'])).fetchall()


def _sweep(params, monkeypatch):
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_dispatch as kbd
    from hermes_cli.kanban_db_connect import connect
    monkeypatch.setenv('HERMES_KANBAN_CRASH_GRACE_SECONDS', '0')
    with closing(connect(board='owned')) as conn:
        crashed = kbd.detect_crashed_workers(conn, board='owned')
        task = kb.get_task(conn, params['task_id'])
        run = conn.execute('SELECT metadata FROM task_runs WHERE id = ?', (params['run_id'],)).fetchone()
        restarts = conn.execute("SELECT payload FROM task_events WHERE task_id = ? AND run_id = ? "
                                "AND kind = 'restart_interrupted'", (params['task_id'], params['run_id'])).fetchall()
    return crashed, task, json.loads(run['metadata'])['end_cause'], [json.loads(r[0]) for r in restarts]


def test_captured_owner_restart_keeps_the_prior_failure_count(request, monkeypatch):
    from gateway.session_kanban import run_task

    import hermes_state_runtime

    owner = request.getfixturevalue(kanban_owner.__name__)(_CONFIG)
    real_resolve, captured_first = hermes_state_runtime.resolve_unknown_session_input, []

    def resolve_after_capture(*args, **kwargs):
        # The capture is on the board before the admission settles: no sweep can book the
        # attempt as settled-but-uncaptured (charged) in between.
        captured_first.append(bool(_sweep_events(owner.params)))
        return real_resolve(*args, **kwargs)

    monkeypatch.setattr(hermes_state_runtime, 'resolve_unknown_session_input', resolve_after_capture)

    async def scenario():
        try:
            sid = (await run_task(owner.connection, owner.params))['session_id']
            _prepare_dead_attempt(owner.params)
            row = _lose_across_restart(owner.authority, sid)
            assert (row['status'], row['outcome']) == ('terminal', 'interrupted')
        finally:
            await owner.close()

    asyncio.run(scenario())
    assert captured_first == [True]
    crashed, task, end, restarts = _sweep(owner.params, monkeypatch)
    assert crashed == [owner.params['task_id']]
    assert task.consecutive_failures == 1 and task.status == 'ready'
    assert end['cause'] == 'confirmed_restart' and end['free'] is True
    [captured] = restarts
    assert captured['restart_id'] == end['outage_id']
    assert captured['cause'].startswith('owner_restart')


def test_owner_restart_without_a_captured_cause_is_charged(request, monkeypatch):
    """The same loss, but the owner's capture failed: a bare interrupted admission is not enough."""
    from gateway import session_unattended_unknown
    from gateway.session_kanban import run_task

    owner = request.getfixturevalue(kanban_owner.__name__)(_CONFIG)
    monkeypatch.setattr(session_unattended_unknown, '_record_card_restart', lambda *a, **k: None)

    async def scenario():
        try:
            sid = (await run_task(owner.connection, owner.params))['session_id']
            _prepare_dead_attempt(owner.params)
            row = _lose_across_restart(owner.authority, sid)
            assert (row['status'], row['outcome']) == ('terminal', 'interrupted')
        finally:
            await owner.close()

    asyncio.run(scenario())
    crashed, task, end, restarts = _sweep(owner.params, monkeypatch)
    assert crashed == [owner.params['task_id']]
    assert restarts == []
    assert task.consecutive_failures == 2
    assert end['cause'] == 'worker_failure' and end['charged'] is True
