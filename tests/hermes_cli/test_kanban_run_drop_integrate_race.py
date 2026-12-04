"""A drop racing an integration the executor already started never ships the dropped change; a
closed-elsewhere ``verify`` stops the issue's running attempt (hermes-agent-dkt.73).

The answers go through the real ``/epic answer`` path and the real run step, on the delivery world
(disposable repository, real runner commit, local verification, integration and final check; fake
publish adapter). The integrate is claimed exactly as the executor claims it, and its real
``run_integration`` result is reported once the drop has been answered.
"""

from __future__ import annotations

import subprocess

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_epic_runs as runs
from hermes_cli import kanban_run_delivery as rd
from hermes_cli import kanban_run_drop as drop
from hermes_cli import kanban_run_handoff as handoff
from hermes_cli import kanban_run_integrate as ri
from tests.hermes_cli import test_kanban_run_delivery as _delivery
from tests.hermes_cli import test_kanban_run_drop_running as _drop
from tests.hermes_cli.test_kanban_run_delivery import FEATURE
from tests.hermes_cli.test_kanban_run_scope_answers import epic, requirement

pytestmark = pytest.mark.usefixtures("epic_beads_healthy")
conn, kanban_home, installed = _delivery.conn, _delivery.kanban_home, _delivery.installed
adapters, delivered = _delivery.adapters, _delivery.delivered
world = _drop.world
ask, ask_elapsed, running_with_work, nothing_of_it_landed = (
    _drop.ask, _drop.ask_elapsed, _drop.running_with_work, _drop.nothing_of_it_landed)


def integrate_running(world):
    """ep-1.1's accepted handoff has an ``integrate`` the executor has already claimed (it is
    building the combined commit). ep-1.2 is required and integrated, so delivery can follow."""
    world.set_terms()
    world.add_requirement("ep-1.2", integrated_sha=world.base)
    ref = world.ref()
    world.start_attempt()
    for rel, text in FEATURE.items():
        (world.checkout / rel).parent.mkdir(parents=True, exist_ok=True)
        (world.checkout / rel).write_text(text)
    saved = world.request()
    assert saved["ok"], saved
    ex = world.executor()
    for _ in range(10):
        runs.run_step(world.conn)
        if any(a["status"] == "reserved" for a in world.integrate_actions()):
            break
        ex.poll_once()
        assert ex.wait_idle(30)
    (action,) = runs.claim_actions(world.conn, kinds=["integrate"])
    assert action["kind"] == "integrate" and runs.action_inputs(action)["issue_id"] == "ep-1.1"
    return action, ref, saved["handoff_id"]


def finish(world, action, **reported):
    """The executor reports the integration it started: its real result unless one is given."""
    if reported:
        outcome, result, reason = reported["outcome"], reported["result"], reported["reason"]
    else:
        outcome, result, reason = ri.run_integration(runs.action_inputs(action), run_id=world.run_id,
                                                     action_id=action["id"])
    assert runs.record_action_result(world.conn, action["id"], outcome=outcome, result=result, reason=reason)
    return result


def contains(world, sha, commit):
    return subprocess.run(["git", "-C", str(world.repo), "merge-base", "--is-ancestor", commit, sha],
                          capture_output=True, check=False).returncode == 0


def no_dropped_change_delivered(world, payload):
    """No issue the receipt lists as dropped has its change in the delivered revision."""
    for issue in payload["dropped"]:
        for row in world.conn.execute(
                "SELECT h.candidate_commit FROM epic_run_handoffs h JOIN epic_run_requirements r "
                "ON r.task_id = h.task_id AND r.run_id = h.run_id WHERE h.run_id = ? AND "
                "(r.issue_id = ? OR r.repair_of = ?) AND h.candidate_commit IS NOT NULL", (world.run_id, issue, issue)):
            assert not contains(world, payload["sha"], row["candidate_commit"]), (
                f"dropped {issue}'s commit {row['candidate_commit']} is in the delivered {payload['sha']}")


def question_status(world, qid):
    return next(q["status"] for q in runs.list_questions(world.conn, world.run_id) if q["id"] == qid)


def notices(world, key):
    return [m["body"] for m in world.conn.execute(
        "SELECT body FROM epic_run_messages WHERE run_id = ? AND message_id = ?", (world.run_id, f"{world.run_id}:{key}"))]


# --------------------------------------------------------------------------
# A drop while an integrate of the issue is running
# --------------------------------------------------------------------------

def test_a_drop_during_a_running_integrate_waits_and_the_landed_change_is_never_delivered_as_dropped(
        world, adapters, delivered):
    action, ref, handoff_id = integrate_running(world)
    question = ask_elapsed(world)

    epic(world, f"answer {question} drop")
    runs.run_step(world.conn)
    runs.run_step(world.conn)

    # The drop waits for the integration already under way; the owner is told once.
    assert requirement(world, "ep-1.1")["status"] != rd.DROPPED
    assert question_status(world, question) == "answered"
    (told,) = notices(world, f"answer_waits:{question}")
    assert "waits" in told and "ep-1.1" in told
    assert len(world.events(drop.ANSWER_WAITS_EVENT)) == 1
    assert world.actions("publish") == []

    result = finish(world, action)  # the combined commit passed: the ref moved by compare-and-swap
    world.drive(2)

    assert result["status"] == ri.INTEGRATED and world.ref() == result["new_sha"] != ref
    row = requirement(world, "ep-1.1")
    assert (row["status"], row["integrated_sha"]) == ("integrated", result["new_sha"])  # not dropped
    assert handoff.get_handoff(world.conn, handoff_id)["status"] == handoff.INTEGRATED
    assert question_status(world, question) == "consumed"
    # The owner is asked before anything is delivered.
    (asked,) = world.question(drop.INTEGRATED_BEFORE_DROP_PREFIX)
    assert asked["status"] == "pending" and asked["issue_id"] == "ep-1.1" and "abandon" in asked["body"]
    assert world.actions("publish") == [] and delivered == []

    epic(world, f"answer {asked['id']} deliver it")
    world.drive(5)

    assert world.run()["status"] == rd.DELIVERED
    ((_, payload),) = delivered
    assert payload["dropped"] == [] and payload["required"] == ["ep-1.1", "ep-1.2"]
    assert payload["sha"] == result["new_sha"]
    no_dropped_change_delivered(world, payload)


def test_a_drop_that_waited_applies_once_the_integrate_did_not_move_the_ref(world):
    action, ref, handoff_id = integrate_running(world)
    question = ask_elapsed(world)
    epic(world, f"answer {question} drop")
    runs.run_step(world.conn)
    assert requirement(world, "ep-1.1")["status"] != rd.DROPPED

    finish(world, action, outcome="failed", result={"error": "boom"}, reason="integration could not run: boom")
    world.drive(3)

    assert requirement(world, "ep-1.1")["status"] == rd.DROPPED
    assert requirement(world, "ep-1.1")["integrated_sha"] is None and world.ref() == ref
    assert handoff.get_handoff(world.conn, handoff_id)["status"] == handoff.SUPERSEDED
    assert world.task().status == "archived"
    assert question_status(world, question) == "consumed"
    assert world.question(drop.INTEGRATED_BEFORE_DROP_PREFIX) == []
    # The retry round reserved before the answer applied was withdrawn, never run.
    assert [a["status"] for a in world.integrate_actions()] == ["accepted", "rejected"]
    assert len(world.events("requirement_dropped")) == 1


def test_a_closed_elsewhere_drop_also_waits_for_a_running_integrate(world, adapters, delivered):
    action, _, _ = integrate_running(world)
    question = ask(world, f"{rd.CLOSED_ELSEWHERE_PREFIX}ep-1.1:1", task_id=world.task_id)
    epic(world, f"answer {question} drop")
    runs.run_step(world.conn)
    assert requirement(world, "ep-1.1")["status"] != rd.DROPPED

    result = finish(world, action)
    world.drive(2)

    assert requirement(world, "ep-1.1")["integrated_sha"] == result["new_sha"] == world.ref()
    assert requirement(world, "ep-1.1")["status"] != rd.DROPPED
    (asked,) = world.question(drop.INTEGRATED_BEFORE_DROP_PREFIX)
    assert asked["status"] == "pending" and delivered == []


# --------------------------------------------------------------------------
# Verify elsewhere stops the running attempt
# --------------------------------------------------------------------------

def test_a_closed_elsewhere_verify_stops_the_running_attempt(world):
    commits, ref = running_with_work(world)
    attempt = world.task().current_run_id
    saved = world.request()
    question = ask(world, f"{rd.CLOSED_ELSEWHERE_PREFIX}ep-1.1:1", task_id=world.task_id)

    epic(world, f"answer {question} verify")
    world.drive(4)

    assert requirement(world, "ep-1.1")["status"] == rd.VERIFY_ELSEWHERE
    assert [p["reason"] for p in world.events("stop_requested", world.task_id)][:1] == [rd.VERIFY_ELSEWHERE_REASON]
    run = world.conn.execute("SELECT * FROM task_runs WHERE id = ?", (attempt,)).fetchone()
    assert run["ended_at"] is not None and world.task().claim_lock is None
    assert world.task().status == "archived"
    assert kb.claim_task(world.conn, world.task_id) is None
    row = handoff.get_handoff(world.conn, saved["handoff_id"])
    assert (row["status"], row["reason"]) == (handoff.SUPERSEDED, rd.VERIFY_ELSEWHERE_REASON)
    nothing_of_it_landed(world, commits, ref)


def test_a_closed_elsewhere_verify_waits_for_a_running_integrate_and_then_counts_its_evidence(world):
    action, _, handoff_id = integrate_running(world)
    question = ask(world, f"{rd.CLOSED_ELSEWHERE_PREFIX}ep-1.1:1", task_id=world.task_id)
    epic(world, f"answer {question} verify")
    runs.run_step(world.conn)
    assert requirement(world, "ep-1.1")["status"] != rd.VERIFY_ELSEWHERE
    assert handoff.get_handoff(world.conn, handoff_id)["status"] == handoff.ACCEPTED

    result = finish(world, action)
    world.drive(2)

    row = requirement(world, "ep-1.1")
    assert (row["status"], row["integrated_sha"]) == ("integrated", result["new_sha"])
    assert handoff.get_handoff(world.conn, handoff_id)["status"] == handoff.INTEGRATED
    assert question_status(world, question) == "consumed"
    assert notices(world, f"closed_elsewhere_integrated:{question}")
