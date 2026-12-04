"""Only confirmed restarts and provider outages are free (beads-epic-runner, durability decision 1).

Board-level checks of the attempt-end classification on the dispatcher's real crash, timeout and
stale-claim sweeps. The owner side (boot recovery capturing the restart) is exercised end to end
in ``tests/gateway/test_kanban_restart_interruption.py``; here the owner's ledger is a minimal
``session_admissions`` table and its capture is :func:`record_owner_restart`, the same write boot
recovery makes.
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import time
from contextlib import closing
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_epic_runs as runs
from hermes_cli.kanban_budget import FREE_END_CAUSES
from hermes_cli.kanban_interruptions import (
    free_interruption_count, record_owner_restart, record_provider_outage,
)

_LOCK = f"{kb._host_prefix()}cause"


@pytest.fixture(autouse=True)
def _beads_healthy(monkeypatch):
    """These tests are not about Beads health: treat every run's Beads as healthy.
    (The real hook refuses a run card until its run has a healthy Beads check.)"""
    from hermes_cli import kanban_run_admission as _adm
    monkeypatch.setattr(_adm, "_DEFAULT_CHECKS_INSTALLED", True)
    monkeypatch.setitem(_adm._CHECKS, "beads_health", (_adm.BEADS_UNAVAILABLE, lambda conn, member: None))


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
def owner_ledger(tmp_path):
    """The owner's admission ledger: ``settle(session, request, status, outcome)`` writes a row."""
    path = tmp_path / "owner-state.db"
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE session_admissions (target_session_id TEXT, request_id TEXT, "
                   "status TEXT, outcome TEXT)")
        db.commit()

    def settle(session_id, request_id, status="terminal", outcome="interrupted"):
        with closing(sqlite3.connect(path)) as db:
            db.execute("DELETE FROM session_admissions WHERE target_session_id=? AND request_id=?",
                       (session_id, request_id))
            db.execute("INSERT INTO session_admissions VALUES (?, ?, ?, ?)",
                       (session_id, request_id, status, outcome))
            db.commit()
    settle.path = path
    return settle


def _dead_pid() -> int:
    proc = subprocess.Popen(["true"])
    proc.wait()
    return proc.pid


def _card(conn, title, *, failures=0, **kwargs):
    tid = kb.create_task(conn, title=title, assignee="worker", **kwargs)
    if failures:
        with kb.write_txn(conn):
            conn.execute("UPDATE tasks SET consecutive_failures = ? WHERE id = ?", (failures, tid))
    return tid


def _start_dead_attempt(conn, tid, *, expire_claim=False) -> int:
    task = kb.claim_task(conn, tid, claimer=_LOCK)
    kbd._set_worker_pid(conn, tid, _dead_pid())
    old = int(time.time()) - 7200
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET started_at = ? WHERE id = ?", (old, tid))
        conn.execute("UPDATE task_runs SET started_at = ? WHERE id = ?", (old, task.current_run_id))
        if expire_claim:
            conn.execute("UPDATE tasks SET claim_expires = ? WHERE id = ?", (old, tid))
    return task.current_run_id


def _owner_admits(conn, tid, run_id, ledger, *, session=None) -> dict:
    """The owner admitted this attempt (its ``owner_admitted`` receipt on the run)."""
    receipt = {"db": str(ledger.path), "session_id": session or f"sess-{tid}",
               "request_id": "kanban:" + json.dumps(["default", tid, run_id], separators=(",", ":")),
               "pid": _dead_pid(), "birth": 1.0}
    with kb.write_txn(conn):
        kb._append_event(conn, tid, "owner_admitted", receipt, run_id=run_id)
    return receipt


def _restart(conn, tid, run_id, ledger, restart_id="restart:host:1:1.0", **admits) -> dict:
    """The attempt was admitted by the owner, lost across its restart: settled interrupted and
    the restart cause captured for that admission."""
    receipt = _owner_admits(conn, tid, run_id, ledger, **admits)
    ledger(receipt["session_id"], receipt["request_id"])
    assert record_owner_restart(kb.kanban_db_path(board="default"), {"task_id": tid, "run_id": run_id},
                                restart_id=restart_id, cause="owner_restart",
                                session_id=receipt["session_id"], request_id=receipt["request_id"])
    return receipt


def _end_cause(conn, run_id) -> dict:
    row = conn.execute("SELECT metadata FROM task_runs WHERE id = ?", (run_id,)).fetchone()
    return json.loads(row["metadata"])["end_cause"]


def test_captured_restart_keeps_a_prior_failure_count_of_one(conn, owner_ledger):
    tid = _card(conn, "restart", failures=1)
    run_id = _start_dead_attempt(conn, tid)
    _restart(conn, tid, run_id, owner_ledger)

    assert kbd.detect_crashed_workers(conn) == [tid]

    task = kb.get_task(conn, tid)
    assert task.consecutive_failures == 1
    assert task.status == "ready"
    end = _end_cause(conn, run_id)
    assert end["cause"] == "confirmed_restart" and end["cause"] in FREE_END_CAUSES
    assert end["free"] is True and end["charged"] is False and end["retry"] is True
    assert end["outage_id"] == "restart:host:1:1.0"


def test_crash_near_an_unrelated_restart_is_charged(conn, owner_ledger):
    """Card B crashes for its own reasons while a restart interrupts card A: only A is free."""
    a, b = _card(conn, "restarted"), _card(conn, "crashed", failures=1)
    run_a, run_b = _start_dead_attempt(conn, a), _start_dead_attempt(conn, b)
    _restart(conn, a, run_a, owner_ledger)

    assert sorted(kbd.detect_crashed_workers(conn)) == sorted([a, b])

    assert kb.get_task(conn, a).consecutive_failures == 0
    assert kb.get_task(conn, b).consecutive_failures == 2
    assert _end_cause(conn, run_b)["cause"] == "worker_failure"
    assert _end_cause(conn, run_b)["charged"] is True


def test_a_bare_interrupted_owner_row_is_charged(conn, owner_ledger):
    """The owner settled the admission interrupted but captured no restart (a lost worker while
    the owner stayed up): that is not a confirmed restart."""
    tid = _card(conn, "bare interrupted", failures=1)
    run_id = _start_dead_attempt(conn, tid)
    receipt = _owner_admits(conn, tid, run_id, owner_ledger)
    owner_ledger(receipt["session_id"], receipt["request_id"])

    assert kbd.detect_crashed_workers(conn) == [tid]

    assert kb.get_task(conn, tid).consecutive_failures == 2
    assert _end_cause(conn, run_id)["cause"] == "worker_failure"


def test_a_restart_captured_for_another_admission_is_not_this_attempts(conn, owner_ledger):
    """The owner's capture names its own session and request; it is never written onto (or
    honoured for) an attempt another admission owns."""
    tid = _card(conn, "foreign capture", failures=1)
    run_id = _start_dead_attempt(conn, tid)
    receipt = _owner_admits(conn, tid, run_id, owner_ledger)
    owner_ledger(receipt["session_id"], receipt["request_id"])
    assert not record_owner_restart(kb.kanban_db_path(board="default"), {"task_id": tid, "run_id": run_id},
                                    restart_id="restart:x", cause="owner_restart",
                                    session_id="some-other-session", request_id=receipt["request_id"])

    assert kbd.detect_crashed_workers(conn) == [tid]
    assert kb.get_task(conn, tid).consecutive_failures == 2


def test_one_restart_under_three_run_cards_counts_once(conn, owner_ledger):
    run = runs.create_run(conn, epic_id="epic-1")
    cards = [_card(conn, f"lane {n}", failures=1) for n in range(3)]
    with kb.write_txn(conn):
        for n, tid in enumerate(cards):
            conn.execute("INSERT INTO epic_run_requirements (run_id, issue_id, task_id, created_at, updated_at) "
                         "VALUES (?, ?, ?, 0, 0)", (run, f"issue-{n}", tid))
    # Three lanes at once: give each a distinct scope so run admission (bead 2.7) admits all three.
    from hermes_cli.kanban_run_admission import set_requirement_scope
    for n in range(3):
        set_requirement_scope(conn, run, f"issue-{n}", [f"lane{n}/"])
    for tid in cards:
        _restart(conn, tid, _start_dead_attempt(conn, tid), owner_ledger, restart_id="restart:host:7:7.0")

    assert sorted(kbd.detect_crashed_workers(conn)) == sorted(cards)

    assert [kb.get_task(conn, tid).consecutive_failures for tid in cards] == [1, 1, 1]
    assert {free_interruption_count(conn, tid) for tid in cards} == {1}


def test_free_interruption_ceiling_charges_a_new_outage_past_it(conn, owner_ledger):
    run = runs.create_run(conn, epic_id="epic-2", terms={"free_interruption_ceiling": 1})
    tid = _card(conn, "ceiling")
    with kb.write_txn(conn):
        conn.execute("INSERT INTO epic_run_requirements (run_id, issue_id, task_id, created_at, updated_at) "
                     "VALUES (?, 'issue', ?, 0, 0)", (run, tid))
    first = _start_dead_attempt(conn, tid)
    _restart(conn, tid, first, owner_ledger, restart_id="restart:one")
    kbd.detect_crashed_workers(conn)
    second = _start_dead_attempt(conn, tid)
    _restart(conn, tid, second, owner_ledger, restart_id="restart:two", session="sess-2")
    kbd.detect_crashed_workers(conn)

    assert _end_cause(conn, first)["free"] is True
    end = _end_cause(conn, second)
    assert end["cause"] == "free_ceiling_reached" and end["cause"] not in FREE_END_CAUSES
    assert end["charged"] is True
    assert kb.get_task(conn, tid).consecutive_failures == 1
    assert free_interruption_count(conn, tid) == 1


def test_timeout_path_records_the_restart_and_does_not_charge(conn, owner_ledger):
    tid = _card(conn, "timeout restart", failures=1, max_runtime_seconds=1)
    run_id = _start_dead_attempt(conn, tid)
    _restart(conn, tid, run_id, owner_ledger)

    assert kbd.enforce_max_runtime(conn, signal_fn=_no_signal) == [tid]

    assert kb.get_task(conn, tid).consecutive_failures == 1
    assert _end_cause(conn, run_id)["cause"] == "confirmed_restart"


def test_timeout_without_evidence_records_a_charged_worker_failure(conn):
    tid = _card(conn, "plain timeout", max_runtime_seconds=1)
    run_id = _start_dead_attempt(conn, tid)
    assert kbd.enforce_max_runtime(conn, signal_fn=_no_signal) == [tid]
    assert kb.get_task(conn, tid).consecutive_failures == 1
    assert _end_cause(conn, run_id) == {"cause": "worker_failure", "free": False, "charged": True, "retry": True}


def test_ambiguous_outcome_is_held_without_retry_or_charge(conn, owner_ledger, tmp_path):
    """The restart was captured, but the owner's admission can no longer be read: nothing proves
    the attempt ended free or failed, so the card is held for reconciliation."""
    tid = _card(conn, "ambiguous", failures=1)
    run_id = _start_dead_attempt(conn, tid, expire_claim=True)
    _restart(conn, tid, run_id, owner_ledger)
    owner_ledger.path.unlink()

    assert kb.release_stale_claims(conn, signal_fn=_no_signal) == 1

    task = kb.get_task(conn, tid)
    assert task.status == "blocked" and task.claim_lock is None
    assert task.consecutive_failures == 1
    end = _end_cause(conn, run_id)
    assert end["cause"] == "ambiguous" and end["retry"] is False and end["charged"] is False
    # Held: neither promoted back nor dispatched.
    kb.recompute_ready(conn)
    assert kb.get_task(conn, tid).status == "blocked"


def test_confirmed_provider_outage_is_free(conn):
    tid = _card(conn, "outage", failures=1)
    run_id = _start_dead_attempt(conn, tid)
    record_provider_outage(conn, tid, run_id, outage_id="outage:codex:quota:1", route="codex",
                           evidence="429 subscription quota exhausted")

    assert kbd.detect_crashed_workers(conn) == [tid]

    assert kb.get_task(conn, tid).consecutive_failures == 1
    end = _end_cause(conn, run_id)
    assert end["cause"] == "confirmed_provider_outage" and end["outage_id"] == "outage:codex:quota:1"
    with pytest.raises(ValueError):
        record_provider_outage(conn, tid, run_id, outage_id="x", route="codex", evidence="")
