"""Acceptance 7.2: failure cases one at a time (hermes-agent-dkt.36).

Spec: beads-epic-runner tasks.md 7.2. Each case drives the real run step, executor, runner commit,
verification, private combined build, compare-and-swap ``git update-ref``, final combined check and
delivery phase on a disposable repository (the delivery world of 4.2a). Faults are injected at the
executor / action boundary (a gateway that claimed an action and died, a deploy adapter that loses
its acknowledgement), at the owner's restart capture (the write boot recovery makes), and at the
worker side (the run handoff tool, the approval layer and the iteration finalizer, called with the
attempt's own environment). Only the publish, deploy and smoke adapters are fakes.

Every case ends with the three checks of ``tests/hermes_cli/epic_run_invariants.py``: one writer per
issue, no duplicate cards, issues, merges or deploys, and restarts not charged.

Cases here: a lost deploy acknowledgement with the old revision still visible; a crash after the
integration ref moved; a forced failed combined check; a parked required issue beside a running
independent issue; an unlisted command; a cancellation during a restart; a late finalizer from a
previous attempt; two confirmed restarts. The other four cases are in the sibling
``test_epic_run_failure_cases_*.py`` files (they need a real Beads board or the route harness).
"""

from __future__ import annotations

import logging
import os
import time

import pytest

from agent import turn_finalizer
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_epic_runs as runs
from hermes_cli import kanban_run_admission as adm
from hermes_cli import kanban_run_delivery as rd
from hermes_cli import kanban_run_handoff as handoff
from hermes_cli import kanban_run_incomplete as inc
from hermes_cli import kanban_run_integrate as ri
from hermes_cli.kanban_interruptions import free_interruption_count, record_owner_restart
from tests.hermes_cli.epic_run_invariants import WriterGuard, assert_invariants, end_causes
from tests.hermes_cli.test_kanban_attempt_binding import _load_dashboard
from tests.hermes_cli.test_kanban_interruption_causes import owner_ledger  # fixtures
from tests.hermes_cli.test_kanban_run_delivery import (  # fixtures
    FEATURE, adapters, conn, delivered, installed, kanban_home, world,
)
from tests.hermes_cli.test_kanban_run_incomplete import add_card, past_attempt, set_cap
from tests.hermes_cli.test_kanban_run_integrate import REF

pytestmark = pytest.mark.usefixtures("epic_beads_healthy")


@pytest.fixture(autouse=True)
def _no_crash_grace(monkeypatch):
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")


@pytest.fixture
def guard(world, monkeypatch):
    return WriterGuard(monkeypatch, world.conn, world.run_id)


@pytest.fixture
def combines(monkeypatch):
    """Counts the private combined builds (each one is a merge the runner could land)."""
    calls = []
    real = ri._combine

    def counting(*args, **kwargs):
        calls.append(args[1:3])
        return real(*args, **kwargs)

    monkeypatch.setattr(ri, "_combine", counting)
    return calls


def _dead_pid() -> int:
    import subprocess
    proc = subprocess.Popen(["true"])
    proc.wait()
    return proc.pid


def _lose_attempt_across_restart(world, task, ledger, restart_id: str) -> None:
    """The attempt's worker died with the gateway, and the owner captured that restart for this
    attempt's own admission (the write boot recovery makes)."""
    kbd._set_worker_pid(world.conn, task.id, _dead_pid())
    old = int(time.time()) - 7200
    with kb.write_txn(world.conn):
        world.conn.execute("UPDATE tasks SET started_at = ? WHERE id = ?", (old, task.id))
        world.conn.execute("UPDATE task_runs SET started_at = ? WHERE id = ?", (old, task.current_run_id))
    session = f"sess-{task.current_run_id}"
    request = "kanban:" + __import__("json").dumps(["default", task.id, task.current_run_id], separators=(",", ":"))
    with kb.write_txn(world.conn):
        kb._append_event(world.conn, task.id, "owner_admitted",
                         {"db": str(ledger.path), "session_id": session, "request_id": request,
                          "pid": _dead_pid(), "birth": 1.0}, run_id=task.current_run_id)
    ledger(session, request)
    assert record_owner_restart(kb.kanban_db_path(board="default"),
                                {"task_id": task.id, "run_id": task.current_run_id},
                                restart_id=restart_id, cause="owner_restart", session_id=session, request_id=request)


def _restart_gateway(world, rounds: int = 2) -> runs.RunStepResult:
    """A fresh gateway: a startup run step on a new connection, then normal ticks."""
    with kbc.connect_closing() as fresh:
        step = runs.run_step(fresh, startup=True)
    world.drive(rounds)
    return step


def _finish_and_deliver(world, rounds=6):
    """A worker attempt that writes the feature and hands off; the runner integrates and delivers."""
    handoff_id = world.hand_off(FEATURE, rounds=rounds)
    row = world.row(handoff_id)
    assert row["status"] == handoff.INTEGRATED, (row["status"], row["reason"])
    return handoff_id


# --------------------------------------------------------------------------
# A lost deploy acknowledgement with the old revision still visible
# --------------------------------------------------------------------------

def test_lost_deploy_acknowledgement_with_the_old_revision_visible(world, adapters, delivered, guard, combines,
                                                                   monkeypatch):
    monkeypatch.setattr(runs, "OBSERVE_RETRY_SECONDS", 0)
    world.set_terms(grant=True)
    adapters.deployer.lose_ack, adapters.deployer.visible = True, False
    _finish_and_deliver(world)
    head = world.head()

    (deploy,) = world.actions("deploy")
    assert deploy["status"] == "unknown" and world.run()["status"] == "active"
    assert adapters.deployer.observed and delivered == []  # staging shows the old revision: pending

    # A gateway restart while the outcome is unknown: still observed, never deployed again.
    _restart_gateway(world, rounds=3)
    (deploy,) = world.actions("deploy")
    assert deploy["status"] == "unknown" and len(adapters.deployer.calls) == 1 and delivered == []

    adapters.deployer.visible = True  # the new revision shows up
    world.drive(3)
    (deploy,) = world.actions("deploy")
    assert (deploy["status"], deploy["outcome"]) == ("accepted", "succeeded")
    assert world.run()["status"] == rd.DELIVERED and len(delivered) == 1
    assert {o.operation_id for o in adapters.deployer.observed} == {adapters.deployer.calls[0].operation_id}
    assert len(adapters.publisher.calls) == 1 and adapters.publisher.calls[0].sha == head

    assert_invariants(world.conn, world.run_id, guard, {world.task_id: 0}, repo=world.repo, ref=REF,
                      base=world.base, integrations=1, combines=combines, deploys=adapters.deployer.calls)


# --------------------------------------------------------------------------
# A crash after the integration ref moved
# --------------------------------------------------------------------------

def test_crash_after_the_integration_ref_moved(world, adapters, delivered, guard, combines):
    world.set_terms()
    sibling = world.advance_branch({"other.txt": "other\n"})
    handoff_id = world.hand_off(FEATURE, rounds=2)
    assert world.row(handoff_id)["status"] == handoff.ACCEPTED
    # A gateway claimed the integrate, moved the ref by compare-and-swap, and died before recording.
    (claimed,) = runs.claim_actions(world.conn, executor_id="exec-dead", kinds=["integrate"])
    outcome, result, _ = ri.run_integration(runs.action_inputs(claimed), run_id=world.run_id, action_id=claimed["id"])
    assert (outcome, result["status"]) == ("succeeded", ri.INTEGRATED)
    merged = result["new_sha"]
    assert world.ref() == merged and world.head() == sibling

    step = _restart_gateway(world, rounds=5)
    assert claimed["id"] in step.unknown

    (action,) = world.integrate_actions()
    assert (action["status"], action["outcome"]) == ("accepted", "succeeded")
    assert runs.action_result(action)["observation"]["recovered"] is True
    assert world.ref() == merged == world.head()
    assert world.row(handoff_id)["status"] == handoff.INTEGRATED and world.task().status == "done"
    (publish,) = adapters.publisher.calls
    assert publish.sha == merged and world.run()["status"] == rd.DELIVERED and len(delivered) == 1

    assert_invariants(world.conn, world.run_id, guard, {world.task_id: 0}, repo=world.repo, ref=REF,
                      base=world.base, integrations=1, combines=combines, deploys=adapters.deployer.calls)


# --------------------------------------------------------------------------
# A forced failed combined check
# --------------------------------------------------------------------------

def test_forced_failed_combined_check(world, adapters, delivered, guard, combines):
    world.set_terms(grant=True)
    # The candidate alone passes; combined with the sibling's new test, the check fails.
    sibling = world.advance_branch({"tests/test_sibling.sh": "test ! -f feature.txt\n"})
    handoff_id = world.hand_off(FEATURE, rounds=4)

    (action,) = world.integrate_actions()
    assert runs.action_result(action)["status"] == ri.CHECKS_FAILED
    assert world.ref() == sibling == world.head()
    assert world.row(handoff_id)["status"] == handoff.ACCEPTED and world.task().status == "review"
    (repair,) = world.repairs()
    assert repair["repair_of"] == "ep-1.1"

    # Later ticks and a restart try nothing again and file no second repair.
    world.drive(3)
    _restart_gateway(world, rounds=3)
    assert len(world.integrate_actions()) == 1 and len(world.repairs()) == 1 and world.ref() == sibling
    assert world.actions("publish") == [] and adapters.publisher.calls == [] and adapters.deployer.calls == []
    assert delivered == [] and world.run()["status"] == "active"

    assert_invariants(world.conn, world.run_id, guard, {world.task_id: 0}, repo=world.repo, ref=REF,
                      base=world.base, integrations=0, deploys=adapters.deployer.calls)
    assert len(combines) == 1


# --------------------------------------------------------------------------
# A parked required issue beside a running independent issue
# --------------------------------------------------------------------------

def test_parked_required_issue_beside_a_running_independent_issue(world, adapters, delivered, guard, combines):
    world.set_terms(grant=True)
    set_cap(world, 3600)
    parked = add_card(world, "ep-1.2")
    past_attempt(world, parked, 2 * 3600)  # its time across retries is past the cap

    running = world.start_attempt()  # ep-1.1 is running when ep-1.2 parks
    world.drive(2)
    assert kb.get_task(world.conn, parked).status == "blocked"
    assert world.task().status == "running" and world.task().current_run_id == running.current_run_id
    assert world.run()["status"] == "active"

    for rel, text in FEATURE.items():
        (world.checkout / rel).write_text(text)
    assert world.request()["ok"]
    world.drive(6)

    assert world.task().status == "done"
    assert world.run()["status"] == inc.INCOMPLETE
    assert world.actions("publish") == [] and adapters.publisher.calls == [] and adapters.deployer.calls == []
    assert delivered == []
    world.drive(3)  # later ticks repeat nothing and never admit the parked card
    assert kb.get_task(world.conn, parked).status == "blocked"
    assert {t for t, _ in guard.claims} == {world.task_id}

    assert_invariants(world.conn, world.run_id, guard, {world.task_id: 0, parked: 0}, repo=world.repo, ref=REF,
                      base=world.base, integrations=1, combines=combines, deploys=adapters.deployer.calls)


# --------------------------------------------------------------------------
# An unlisted command
# --------------------------------------------------------------------------

NEEDS_APPROVAL = "chmod 777 build/out"  # flagged dangerous, not a fixed deny: needs an approval


def test_unlisted_command_blocks_with_capability_then_resumes(world, adapters, delivered, guard, combines,
                                                             monkeypatch):
    from tools import approval
    from tools import run_worker_policy as policy
    from tools.run_worker_denies import NEVER_ENV
    monkeypatch.setenv("HERMES_SINGLE_QUERY_SESSION", "1")  # a card attempt: nobody can answer
    for var in ("HERMES_YOLO_MODE", "HERMES_EXEC_ASK", "HERMES_INTERACTIVE", "HERMES_GATEWAY_SESSION", NEVER_ENV):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(approval, "_YOLO_MODE_FROZEN", False)
    with kb.write_txn(world.conn):  # goal mode, where the worker's own kanban_block may not use the kind
        world.conn.execute("UPDATE tasks SET goal_mode = 1 WHERE id = ?", (world.task_id,))
    world.set_terms()

    first = world.start_attempt()
    assert os.environ.get(policy.RUN_WORKER_ENV) == "1"
    verdict = approval.check_all_command_guards(NEEDS_APPROVAL, "local")
    assert verdict["approved"] is False and verdict.get("capability_block") is True
    task = world.task()
    assert task.status == "blocked" and task.current_run_id is None
    (block,) = [e for e in world.events("blocked", world.task_id) if e and e.get("kind") == "capability"]
    assert NEEDS_APPROVAL in block["reason"]

    world.drive(3)  # the runner neither retries nor hands off a blocked card
    assert world.task().status == "blocked" and len(guard.claims) == 1
    assert runs.list_actions(world.conn, world.run_id) == [] or not world.actions("commit")

    # Not parked (hermes-agent-dkt.68): the run stays active and waits on the owner, with one
    # message naming the command, and a claim right after the owner's unblock is admitted.
    assert world.run()["status"] == "active" and inc.parked_issues(world.conn, world.run_id) == []
    (message,) = world.conn.execute("SELECT body FROM epic_run_messages WHERE run_id = ? AND kind = 'blocker'",
                                    (world.run_id,)).fetchall()
    assert NEEDS_APPROVAL in message["body"] and "parked" not in message["body"]
    assert kb.unblock_task(world.conn, world.task_id)  # the owner approves and resumes it
    assert adm.check_claim(world.conn, world.task_id) is None
    _finish_and_deliver(world)
    assert world.run()["status"] == rd.DELIVERED and len(delivered) == 1
    assert [c[0] for c in guard.claims] == [world.task_id, world.task_id]
    assert guard.claims[0][1] == first.current_run_id != guard.claims[1][1]

    assert_invariants(world.conn, world.run_id, guard, {world.task_id: 0}, repo=world.repo, ref=REF,
                      base=world.base, integrations=1, combines=combines, deploys=adapters.deployer.calls)


# --------------------------------------------------------------------------
# A cancellation during a restart
# --------------------------------------------------------------------------

def test_cancellation_during_a_restart(world, adapters, delivered, guard, combines, owner_ledger, monkeypatch):
    world.set_terms()
    task = world.start_attempt()
    attempt = task.current_run_id
    _lose_attempt_across_restart(world, task, owner_ledger, "restart:host:9:9.0")
    real_terminate = kb._terminate_reclaimed_worker

    def restart_sweep_lands_now(*args, **kwargs):
        with kbc.connect() as sweeper:  # the restarted dispatcher's own connection
            assert kbd.detect_crashed_workers(sweeper) == [world.task_id]
        return real_terminate(*args, **kwargs)

    monkeypatch.setattr(kb, "_terminate_reclaimed_worker", restart_sweep_lands_now)
    _mod, client = _load_dashboard()
    assert client.post(f"/api/plugins/kanban/runs/{attempt}/terminate", json={"reason": "stop it"}).status_code == 200
    monkeypatch.setattr(kb, "_terminate_reclaimed_worker", real_terminate)

    # Stopped: the stop outranks the restart, and nothing re-dispatches it after the restart.
    _restart_gateway(world, rounds=3)
    for _ in range(2):
        result = kbd.DispatchResult()
        kbd._run_reclaim_phase(world.conn, result, stale_timeout_seconds=0, failure_limit=4, reconcile_orphans=True)
        kb.recompute_ready(world.conn)
    t = world.task()
    assert t.status == "blocked" and t.claim_lock is None and t.current_run_id is None
    assert end_causes(world.conn, world.task_id)[-1]["cause"] == "cancelled"
    assert world.task_id not in [r["id"] for r in kbd._lane_rows(world.conn, "ready")]
    assert len(guard.claims) == 1 and world.actions() == []

    # Not parked (hermes-agent-dkt.68): the run stays active, waits on the owner, publishes nothing.
    assert world.run()["status"] == "active" and inc.parked_issues(world.conn, world.run_id) == []
    assert adm.check_claim(world.conn, world.task_id).reason == adm.STOPPED
    assert kb.unblock_task(world.conn, world.task_id)  # only the owner's resume releases it
    assert adm.check_claim(world.conn, world.task_id) is None
    _finish_and_deliver(world)
    assert world.run()["status"] == rd.DELIVERED and len(delivered) == 1

    assert_invariants(world.conn, world.run_id, guard, {world.task_id: 0}, repo=world.repo, ref=REF,
                      base=world.base, integrations=1, combines=combines, deploys=adapters.deployer.calls)


def _assert_stopped_then_deliver(world, adapters, delivered, guard, combines, attempt, end_cause):
    """Case 8's ending: stopped (a durable stop on ``attempt``, blocked, uncharged, never
    re-dispatched), and only the owner's resume starts one new attempt that delivers."""
    _restart_gateway(world, rounds=3)
    for _ in range(2):
        result = kbd.DispatchResult()
        kbd._run_reclaim_phase(world.conn, result, stale_timeout_seconds=0, failure_limit=4, reconcile_orphans=True)
        kb.recompute_ready(world.conn)
    t = world.task()
    assert t.status == "blocked" and t.claim_lock is None and t.current_run_id is None
    assert t.consecutive_failures == 0
    assert end_causes(world.conn, world.task_id)[-1]["cause"] == end_cause
    assert world.conn.execute("SELECT COUNT(*) FROM task_events WHERE task_id = ? AND run_id = ? "
                              "AND kind = 'stop_requested'", (world.task_id, attempt)).fetchone()[0] == 1
    assert world.task_id not in [r["id"] for r in kbd._lane_rows(world.conn, "ready")]
    assert len(guard.claims) == 1 and world.actions() == []
    assert adm.check_claim(world.conn, world.task_id).reason == adm.STOPPED
    assert kb.unblock_task(world.conn, world.task_id)
    _finish_and_deliver(world)
    assert world.run()["status"] == rd.DELIVERED and len(delivered) == 1
    assert_invariants(world.conn, world.run_id, guard, {world.task_id: 0}, repo=world.repo, ref=REF,
                      base=world.base, integrations=1, combines=combines, deploys=adapters.deployer.calls)


def test_cancellation_after_the_restart_released_the_attempt(world, adapters, delivered, guard, combines,
                                                             owner_ledger):
    """Case 8, other ordering (hermes-agent-dkt.69): the restart sweep books the attempt first
    (free, back to ``ready``), then the owner's Terminate aimed at that attempt arrives. Nothing is
    running, so only ``stop_released_attempt`` can stop the card; without it the card would be
    re-dispatched."""
    world.set_terms()
    task = world.start_attempt()
    attempt = task.current_run_id
    _lose_attempt_across_restart(world, task, owner_ledger, "restart:host:8:8.0")
    assert kbd.detect_crashed_workers(world.conn) == [world.task_id]
    assert world.task().status == "ready"

    _mod, client = _load_dashboard()
    assert client.post(f"/api/plugins/kanban/runs/{attempt}/terminate", json={"reason": "stop it"}).status_code == 200

    # The attempt's own end stays the free restart; the stop is recorded on that same run.
    _assert_stopped_then_deliver(world, adapters, delivered, guard, combines, attempt, "confirmed_restart")


def test_cancellation_with_the_workers_own_end_between_stop_and_release(world, adapters, delivered, guard,
                                                                         combines, monkeypatch):
    """Case 8, other ordering (hermes-agent-dkt.69): the Terminate's durable stop is written, then
    the attempt's own iteration finalizer (the worker ending as the gateway goes down) releases the
    claim before the Terminate does. Only the ``stop_requested`` check in ``_record_task_failure``
    keeps that end from charging the card and putting it back to ``ready``."""
    world.set_terms()
    task = world.start_attempt()
    attempt = task.current_run_id
    real_terminate = kb._terminate_reclaimed_worker

    def worker_ends_now(*args, **kwargs):
        # The finalizer runs with the attempt's own identity (start_attempt set it in the env).
        turn_finalizer._record_kanban_budget_exhausted(world.task_id, 60, 60, logging.getLogger(__name__))
        return real_terminate(*args, **kwargs)

    monkeypatch.setattr(kb, "_terminate_reclaimed_worker", worker_ends_now)
    _mod, client = _load_dashboard()
    assert client.post(f"/api/plugins/kanban/runs/{attempt}/terminate", json={"reason": "stop it"}).status_code == 200
    monkeypatch.setattr(kb, "_terminate_reclaimed_worker", real_terminate)

    _assert_stopped_then_deliver(world, adapters, delivered, guard, combines, attempt, "cancelled")


# --------------------------------------------------------------------------
# A late finalizer from a previous attempt
# --------------------------------------------------------------------------

_ATTEMPT_ENV = ("HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID", "HERMES_KANBAN_CLAIM_LOCK")


def test_late_finalizer_from_a_previous_attempt(world, adapters, delivered, guard, combines, owner_ledger,
                                                monkeypatch):
    world.set_terms()
    a = world.start_attempt()
    a_env = {k: os.environ[k] for k in _ATTEMPT_ENV}
    _lose_attempt_across_restart(world, a, owner_ledger, "restart:host:3:3.0")
    assert kbd.detect_crashed_workers(world.conn) == [world.task_id]

    b = world.start_attempt()
    b_env = {k: os.environ[k] for k in _ATTEMPT_ENV}
    assert b.current_run_id != a.current_run_id
    (world.checkout / "feature.txt").write_text(FEATURE["feature.txt"])

    # Attempt A's iteration finalizer and its handoff request arrive now, with A's identity.
    for k, v in a_env.items():
        monkeypatch.setenv(k, v)
    turn_finalizer._record_kanban_budget_exhausted(world.task_id, 60, 60, logging.getLogger(__name__))
    late = world.request(summary="A's late handoff")
    assert not late.get("ok"), late
    for k, v in b_env.items():
        monkeypatch.setenv(k, v)

    t = world.task()
    assert (t.status, t.current_run_id, t.claim_lock) == ("running", b.current_run_id, b.claim_lock)
    assert t.consecutive_failures == 0
    assert world.conn.execute("SELECT COUNT(*) FROM epic_run_handoffs WHERE task_id = ?",
                              (world.task_id,)).fetchone()[0] == 0

    # B carries on to an integrated, delivered handoff.
    (world.checkout / "tests").mkdir(exist_ok=True)
    (world.checkout / "tests" / "test_feature.sh").write_text(FEATURE["tests/test_feature.sh"])
    saved = world.request()
    assert saved["ok"], saved
    world.drive(6)
    assert world.row(saved["handoff_id"])["status"] == handoff.INTEGRATED
    assert world.run()["status"] == rd.DELIVERED and len(delivered) == 1

    assert_invariants(world.conn, world.run_id, guard, {world.task_id: 0}, repo=world.repo, ref=REF,
                      base=world.base, integrations=1, combines=combines, deploys=adapters.deployer.calls)


# --------------------------------------------------------------------------
# Two confirmed restarts
# --------------------------------------------------------------------------

def test_two_confirmed_restarts(world, adapters, delivered, guard, combines, owner_ledger):
    world.set_terms()
    for n in (1, 2):
        task = world.start_attempt()
        _lose_attempt_across_restart(world, task, owner_ledger, f"restart:host:{n}:{n}.0")
        _restart_gateway(world, rounds=1)
        assert kbd.detect_crashed_workers(world.conn) == [world.task_id]
        t = world.task()
        assert t.status == "ready" and t.consecutive_failures == 0
    assert free_interruption_count(world.conn, world.task_id) == 2
    assert [e["cause"] for e in end_causes(world.conn, world.task_id)] == ["confirmed_restart"] * 2

    _finish_and_deliver(world)
    assert world.run()["status"] == rd.DELIVERED and len(delivered) == 1
    assert len(guard.claims) == 3

    assert_invariants(world.conn, world.run_id, guard, {world.task_id: 0}, repo=world.repo, ref=REF,
                      base=world.base, integrations=1, combines=combines, deploys=adapters.deployer.calls)
