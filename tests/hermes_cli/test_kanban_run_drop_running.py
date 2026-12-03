"""Dropping an issue while its attempt runs stops it, and nothing of it is committed, verified or
integrated (hermes-agent-dkt.72).

The drop answers go through the real ``/epic answer`` path and the real run step, on the delivery
world (disposable repository, real runner commit, local verification and integration).
"""

from __future__ import annotations

import json

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_epic_runs as runs
from hermes_cli import kanban_run_delivery as rd
from hermes_cli import kanban_run_drop as drop
from hermes_cli import kanban_run_elapsed as ela
from hermes_cli import kanban_run_handoff as handoff
from tests.hermes_cli import test_kanban_run_delivery as _delivery
from tests.hermes_cli.test_kanban_run_delivery import FEATURE
from tests.hermes_cli.test_kanban_run_scope_answers import epic, requirement
from tests.hermes_cli import test_kanban_run_scope_answers as _scope

pytestmark = pytest.mark.usefixtures("epic_beads_healthy")
conn, kanban_home, installed = _delivery.conn, _delivery.kanban_home, _delivery.installed
world = _scope.world


def ask(world, key, issue_id="ep-1.1", task_id=None):
    with kb.write_txn(world.conn):
        qid, _ = runs.record_question(world.conn, world.run_id, key, "a question about the issue",
                                      task_id=task_id, issue_id=issue_id)
    return qid


def ask_elapsed(world, n=1):
    return ask(world, f"{ela.QUESTION_PREFIX}{world.task_id}:{n}", task_id=world.task_id)


def running_with_work(world):
    """ep-1.1's attempt is running and has written its change; ep-1.2 is still required."""
    world.set_terms()
    world.add_requirement("ep-1.2")
    world.start_attempt()
    for rel, text in FEATURE.items():
        (world.checkout / rel).parent.mkdir(parents=True, exist_ok=True)
        (world.checkout / rel).write_text(text)
    assert world.task().status == "running"
    return world.commits(), world.ref()


def handoffs(world):
    return handoff.list_handoffs(world.conn, task_id=world.task_id)


def nothing_of_it_landed(world, commits, ref):
    assert world.commits() == commits  # the runner made no commit in the attempt's checkout
    assert all(h["candidate_commit"] is None for h in handoffs(world))
    assert all(a["status"] == "rejected" for a in world.actions("commit"))
    assert [a for a in world.actions("verify") if not rd.is_final_check(a["kind"], a["action_key"])] == []
    assert world.integrate_actions() == [] and world.ref() == ref
    assert requirement(world, "ep-1.1")["integrated_sha"] is None


def one_writer_holds(world):
    world.drive(2)
    assert world.task().status == "archived"
    assert kb.claim_task(world.conn, world.task_id) is None  # never admitted again
    assert world.conn.execute("SELECT COUNT(*) FROM epic_run_requirements WHERE run_id = ? AND "
                              "(issue_id = 'ep-1.1' OR repair_of = 'ep-1.1')", (world.run_id,)).fetchone()[0] == 1


# --------------------------------------------------------------------------
# A drop during a running attempt
# --------------------------------------------------------------------------

def test_a_drop_during_a_running_attempt_stops_it_and_nothing_of_it_is_committed_verified_or_integrated(world):
    commits, ref = running_with_work(world)
    attempt = world.task().current_run_id
    question = ask_elapsed(world)

    epic(world, f"answer {question} drop")
    world.drive(1)

    assert requirement(world, "ep-1.1")["status"] == rd.DROPPED
    # Stopped through the cancellation path: the durable stop on its attempt, then the claim released.
    assert [p["reason"] for p in world.events("stop_requested", world.task_id)][:1] == [drop.STOP_REASON]
    run = world.conn.execute("SELECT * FROM task_runs WHERE id = ?", (attempt,)).fetchone()
    assert run["ended_at"] is not None and world.task().claim_lock is None
    assert world.task().status == "archived"
    (event,) = world.events("requirement_dropped")
    assert event["stopped"] == [world.task_id]
    # The stopped worker's late handoff is never committed, verified or integrated.
    late = world.request()
    world.drive(4)
    assert not late.get("ok") or handoff.get_handoff(world.conn, late["handoff_id"])["status"] == handoff.SUPERSEDED
    nothing_of_it_landed(world, commits, ref)
    one_writer_holds(world)


def test_a_handoff_saved_just_before_the_drop_is_superseded_without_a_commit(world):
    commits, ref = running_with_work(world)
    saved = world.request()
    assert saved["ok"], saved
    question = ask_elapsed(world)
    epic(world, f"answer {question} drop")

    # One step: the handoff phase reserves the runner's commit, then the answer drops the issue.
    runs.run_step(world.conn)
    world.drive(4)

    row = handoff.get_handoff(world.conn, saved["handoff_id"])
    assert (row["status"], row["candidate_commit"]) == (handoff.SUPERSEDED, None)
    assert "dropped" in row["reason"]
    (commit,) = world.actions("commit")
    assert (commit["status"], commit["reason"]) == ("rejected", drop.STOP_REASON)  # withdrawn before it ran
    nothing_of_it_landed(world, commits, ref)
    one_writer_holds(world)


def test_a_stamped_handoff_of_a_dropped_issue_is_superseded_and_its_card_archived(world):
    world.set_terms()
    world.add_requirement("ep-1.2")
    ref = world.ref()
    world.hand_off_with(FEATURE, rounds=1)
    (req,) = handoffs(world)
    assert req["status"] == handoff.STAMPED and world.task().status == "review"
    question = ask_elapsed(world)

    epic(world, f"answer {question} drop")
    world.drive(4)

    assert handoff.get_handoff(world.conn, req["handoff_id"])["status"] == handoff.SUPERSEDED
    assert world.task().status == "archived"
    assert world.integrate_actions() == [] and world.ref() == ref


# --------------------------------------------------------------------------
# Belt and braces: verify and integrate refuse a dropped issue's work
# --------------------------------------------------------------------------

def _mark_dropped(world):
    with kb.write_txn(world.conn):  # the row alone, as if the worker finished in the drop's own step
        world.conn.execute("UPDATE epic_run_requirements SET status = 'dropped' WHERE run_id = ? AND issue_id = 'ep-1.1'",
                           (world.run_id,))


def test_the_handoff_phase_never_commits_for_a_dropped_issue(world):
    commits, ref = running_with_work(world)
    saved = world.request()
    _mark_dropped(world)
    world.drive(4)
    assert handoff.get_handoff(world.conn, saved["handoff_id"])["status"] == handoff.SUPERSEDED
    nothing_of_it_landed(world, commits, ref)


def test_verify_and_integrate_refuse_a_dropped_issue(world):
    world.set_terms()
    world.add_requirement("ep-1.2")
    ref = world.ref()
    world.hand_off_with(FEATURE, rounds=1)
    (req,) = handoffs(world)
    assert req["status"] == handoff.STAMPED
    _mark_dropped(world)
    world.drive(4)

    assert handoff.get_handoff(world.conn, req["handoff_id"])["status"] == handoff.STAMPED  # never accepted
    assert world.integrate_actions() == [] and world.ref() == ref
    for action in world.actions("verify"):  # one reserved before the drop ran; its verdict is ignored
        assert any(e["kind"] == "verify_ignored" and json.loads(e["payload"])["reason"] == "its issue was dropped"
                   for e in runs.list_events(world.conn, world.run_id) if e["action_id"] == action["id"])


# --------------------------------------------------------------------------
# Leftover questions, and the closed-elsewhere drop
# --------------------------------------------------------------------------

def test_a_drop_closes_the_other_open_questions_about_the_issue(world):
    world.set_terms()
    world.add_requirement("ep-1.2")
    answered = ask_elapsed(world, 1)
    leftover = ask_elapsed(world, 2)  # e.g. the elapsed-cap question of another parked card of it
    other = ask(world, "elapsed_cap:other:1", issue_id="ep-1.2")

    epic(world, f"answer {answered} drop")
    world.drive(1)

    rows = {q["id"]: q for q in runs.list_questions(world.conn, world.run_id)}
    assert rows[leftover]["status"] == "consumed" and "dropped" in rows[leftover]["answer"]
    assert rows[other]["status"] == "pending"  # another issue's question stays open
    assert [e["question_id"] for e in world.events(drop.QUESTION_CLOSED_EVENT)] == [leftover]
    (event,) = world.events("requirement_dropped")
    assert event["closed_questions"] == [leftover]
    assert f"#{leftover}" not in _scope.status_text(world).split("Dropped from scope")[0]


def test_a_closed_elsewhere_drop_also_stops_the_running_attempt(world):
    commits, ref = running_with_work(world)
    saved = world.request()
    question = ask(world, f"{rd.CLOSED_ELSEWHERE_PREFIX}ep-1.1:1", task_id=world.task_id)

    epic(world, f"answer {question} drop")
    world.drive(4)

    assert requirement(world, "ep-1.1")["status"] == rd.DROPPED
    assert handoff.get_handoff(world.conn, saved["handoff_id"])["status"] == handoff.SUPERSEDED
    nothing_of_it_landed(world, commits, ref)
    one_writer_holds(world)
