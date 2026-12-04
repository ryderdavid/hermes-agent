"""Answering a held run's question unblocks or settles it (hermes-agent-dkt.58).

An answer used to be consumed whatever its kind, but only block-recurrence, elapsed-cap,
closed-elsewhere and provider-outage questions had a consumer that applied it. A failed final check,
a failed early check of a verify-elsewhere issue, a delivery step, a verification or an integration
that could not run, and a foreign integration head all stayed held after the owner answered. These
tests answer each through the real ``/epic answer`` path where it matters
(``kanban_epic_run_chat.run_command`` → ``answer_question`` → the ``chat_answers`` phase) and drive
the real run step and executor on a disposable repository, as the delivery tests do.
"""

from __future__ import annotations

import json

import pytest

from gateway import epic_run_delivery as gwd
from gateway.epic_run_executor import DEFAULT_REGISTRY
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_epic_run_chat as chat
from hermes_cli import kanban_epic_runs as runs
from hermes_cli import kanban_run_delivery as rd
from hermes_cli import kanban_run_handoff as handoff
from hermes_cli import kanban_run_integrate as ri
from hermes_cli import kanban_run_release as release
from hermes_cli import kanban_run_question_retry as retry
from tests.hermes_cli import test_kanban_run_delivery as _delivery
from tests.hermes_cli.test_kanban_run_delivery import (_closed_elsewhere_prerequisite, _early_checks,
                                                       DeliveryWorld, FEATURE)
from tests.hermes_cli.test_kanban_run_integrate import BRANCH, REF, _accepted_with_integrate_reserved
from tests.hermes_cli.test_kanban_run_verify import CHECK, LocalContext
from tests.hermes_cli.test_kanban_run_worker import _git

pytestmark = pytest.mark.usefixtures("epic_beads_healthy")
# The delivery tests' fixtures: the board, the installed phases (with the chat's answer phase),
# the fake publish, deploy and smoke adapters, and the delivered hook.
conn, kanban_home, installed = _delivery.conn, _delivery.kanban_home, _delivery.installed
adapters, delivered = _delivery.adapters, _delivery.delivered

CHAT = "chat-dkt58"


@pytest.fixture
def world(conn, kanban_home, tmp_path, monkeypatch):
    w = DeliveryWorld(conn, kanban_home, tmp_path, monkeypatch)
    w.set_terms()
    with kb.write_txn(w.conn):  # the run was started from this chat
        w.conn.execute("UPDATE epic_runs SET origin = ? WHERE id = ?",
                       (json.dumps({"session_id": CHAT, "home": str(kanban_home)}), w.run_id))
    try:
        yield w
    finally:
        w.close()


@pytest.fixture
def flaky(monkeypatch):
    """The check command fails while ``failing`` is set, the way an unreachable share would."""
    state = {"failing": False}
    real = LocalContext.execute

    def execute(self, command, cwd, timeout):
        if state["failing"] and command == CHECK:
            return 1, "the check's network share is unreachable\n", False
        return real(self, command, cwd, timeout)
    monkeypatch.setattr(LocalContext, "execute", execute)
    return state


def epic_answer(world, question, text):
    """``/epic answer <n> <text>`` from the run's chat."""
    reply = chat.run_command(f"answer {question['id']} {text}", session_ids={CHAT}, home=str(world.home),
                             boards=[("default", kb.kanban_db_path())])
    assert reply.startswith(f"Answer recorded for question #{question['id']}"), reply


def status(world, question):
    return world.conn.execute("SELECT status FROM epic_run_questions WHERE id = ?", (question["id"],)).fetchone()[0]


def blockers(world):
    return rd.publish_blockers(world.conn, world.run())


# --------------------------------------------------------------------------
# final_check_failed: the answer runs the check again
# --------------------------------------------------------------------------

def test_an_answered_final_check_failure_runs_the_check_again_and_publishes(world, adapters, delivered, flaky):
    DEFAULT_REGISTRY.unregister("publish")
    world.hand_off(FEATURE, rounds=4)
    final_sha = world.commit_on_branch(files={"notes.txt": "a sibling's note\n"})  # evidence is now older
    adapters.register()
    flaky["failing"] = True
    world.drive(3)
    (question,) = world.question("final_check_failed:")
    assert adapters.publisher.calls == [] and len(world.final_checks()) == 1

    flaky["failing"] = False  # the owner fixed the share
    epic_answer(world, question, "the share is back, run it again")
    world.drive(5)

    assert status(world, question) == "consumed"
    first, again = world.final_checks()
    assert runs.action_result(first)["passed"] is False and runs.action_result(again)["passed"] is True
    assert runs.action_inputs(again)["sha"] == final_sha
    (req,) = adapters.publisher.calls
    assert req.sha == final_sha and world.run()["status"] == rd.DELIVERED
    assert len(delivered) == 1


def test_a_final_check_that_fails_again_asks_again_under_a_new_key(world, adapters, flaky):
    DEFAULT_REGISTRY.unregister("publish")
    world.hand_off(FEATURE, rounds=4)
    final_sha = world.commit_on_branch(files={"notes.txt": "a sibling's note\n"})
    adapters.register()
    flaky["failing"] = True
    world.drive(3)
    (question,) = world.question("final_check_failed:")

    chat.answer_question(world.conn, world.run_id, "try again", question_id=question["id"])
    world.drive(4)

    asked = world.question("final_check_failed:")
    assert [q["question_key"] for q in asked] == [f"final_check_failed:{final_sha}",
                                                   f"final_check_failed:{final_sha}:retry1"]
    assert [q["status"] for q in asked] == ["consumed", "pending"]
    assert len(world.final_checks()) == 2 and adapters.publisher.calls == []


# --------------------------------------------------------------------------
# delivery_blocked: the answer gives the step a fresh budget of rounds
# --------------------------------------------------------------------------

def test_an_answered_delivery_block_publishes_once_the_cause_is_fixed(world, adapters, delivered, monkeypatch):
    monkeypatch.setattr(rd, "RETRY_SECONDS", 0)
    real = adapters.publisher.publish
    broken = {"on": True}

    def publish(req):
        if broken["on"]:
            raise gwd.DeliveryFailed("the fork rejected the push: no credentials")
        return real(req)
    monkeypatch.setattr(adapters.publisher, "publish", publish)
    world.hand_off(FEATURE, rounds=8)
    head = world.head()
    (question,) = world.question("delivery_blocked:")
    assert question["question_key"] == f"delivery_blocked:publish:{head}"
    assert [a["outcome"] for a in world.actions("publish")] == ["failed"] * rd.MAX_ROUNDS

    broken["on"] = False
    epic_answer(world, question, "credentials are fixed")
    world.drive(4)

    assert status(world, question) == "consumed"
    assert [a["outcome"] for a in world.actions("publish")] == ["failed"] * rd.MAX_ROUNDS + ["succeeded"]
    assert world.actions("publish")[-1]["action_key"] == f"publish:{head}:{rd.MAX_ROUNDS + 1}"
    assert world.run()["status"] == rd.DELIVERED and len(delivered) == 1
    retried = [e for e in world.events(retry.RETRY_EVENT)]
    assert [e["base"] for e in retried] == [f"delivery_blocked:publish:{head}"]


# --------------------------------------------------------------------------
# verify_elsewhere_failed: drop, or run the early check again
# --------------------------------------------------------------------------

def _failing_early_check(world, flaky):
    _, question_id = _closed_elsewhere_prerequisite(world)
    chat.answer_question(world.conn, world.run_id, "verify", question_id=question_id)
    flaky["failing"] = True
    world.drive(3)
    (asked,) = world.question("verify_elsewhere_failed:")
    assert release.readiness(world.conn, world.run_id)["ep-1.1"]["ready"] is False
    assert any("unanswered" in b for b in blockers(world))
    return asked


def test_drop_takes_a_failing_verify_elsewhere_issue_out_of_scope_and_releases_its_dependants(
        world, adapters, flaky):
    question = _failing_early_check(world, flaky)

    epic_answer(world, question, "drop it")
    world.drive(1)

    assert status(world, question) == "consumed"
    row = world.conn.execute("SELECT status FROM epic_run_requirements WHERE run_id = ? AND issue_id = 'ep-1.0'",
                             (world.run_id,)).fetchone()
    assert row["status"] == rd.DROPPED
    assert release.readiness(world.conn, world.run_id)["ep-1.1"] == {"ready": True, "waiting_on": []}
    assert not any("question" in b for b in blockers(world))
    assert len(_early_checks(world)) == 1  # nothing is checked again

    flaky["failing"] = False  # ep-1.1 now runs and integrates; the run delivers without ep-1.0
    kb.recompute_ready(world.conn)
    assert world.task().status == "ready"
    world.hand_off(FEATURE, rounds=5)
    assert world.run()["status"] == rd.DELIVERED


def test_any_other_answer_runs_the_early_check_again(world, adapters, flaky):
    question = _failing_early_check(world, flaky)

    flaky["failing"] = False
    epic_answer(world, question, "the share is back")
    world.drive(3)

    assert status(world, question) == "consumed"
    first, again = _early_checks(world)
    assert runs.action_result(first)["passed"] is False and runs.action_result(again)["passed"] is True
    assert release.readiness(world.conn, world.run_id)["ep-1.1"] == {"ready": True, "waiting_on": []}
    assert world.conn.execute("SELECT status FROM epic_run_requirements WHERE run_id = ? AND issue_id = 'ep-1.0'",
                              (world.run_id,)).fetchone()["status"] == rd.VERIFY_ELSEWHERE


# --------------------------------------------------------------------------
# verify_blocked: the answer gives verification a fresh budget of rounds
# --------------------------------------------------------------------------

def test_an_answered_verification_block_verifies_and_the_run_delivers(world, adapters, delivered):
    LocalContext.preflight_error = "the verification clone is not visible inside the container"
    handoff_id = world.hand_off(FEATURE, rounds=6)
    (question,) = world.question("verify_blocked:")
    assert question["issue_id"] == "ep-1.1" and world.row(handoff_id)["status"] == handoff.STAMPED

    # Answered while the cause is still there: three more rounds, then a new question.
    chat.answer_question(world.conn, world.run_id, "try again", question_id=question["id"])
    world.drive(5)
    assert [q["question_key"] for q in world.question("verify_blocked:")] == [
        f"verify_blocked:{handoff_id}", f"verify_blocked:{handoff_id}:retry1"]
    assert len(world.verify_actions()) == 6

    LocalContext.preflight_error = None
    epic_answer(world, world.question("verify_blocked:")[-1], "fixed the mount")
    world.drive(6)

    assert world.row(handoff_id)["status"] == handoff.INTEGRATED
    assert world.run()["status"] == rd.DELIVERED and len(delivered) == 1


# --------------------------------------------------------------------------
# integrate_blocked: the answer gives integration a fresh budget of rounds
# --------------------------------------------------------------------------

def test_an_answered_integration_block_integrates_and_the_run_delivers(world, adapters, delivered):
    handoff_id = _accepted_with_integrate_reserved(world, FEATURE)
    LocalContext.preflight_error = "the integration container cannot start"
    world.drive(5)
    (question,) = world.question("integrate_blocked:")
    assert len(world.integrate_actions()) == ri.MAX_INTEGRATE_ROUNDS
    assert any("unanswered" in b for b in blockers(world))

    LocalContext.preflight_error = None
    epic_answer(world, question, "the container starts now")
    world.drive(5)

    assert status(world, question) == "consumed"
    assert world.row(handoff_id)["status"] == handoff.INTEGRATED and world.ref() == world.head()
    assert world.run()["status"] == rd.DELIVERED and len(delivered) == 1


# --------------------------------------------------------------------------
# integration_held (a foreign head): accept, or reset the branch and retry
# --------------------------------------------------------------------------

def _held_on_a_foreign_head(world):
    handoff_id = _accepted_with_integrate_reserved(world, FEATURE)
    foreign = world.advance_branch({"foreign.txt": "someone else\n"})
    runs.set_expected_head(world.conn, world.run_id, world.base)  # the run never saw it
    world.drive(3)
    (question,) = world.question(ri.HELD_QUESTION_PREFIX)
    assert foreign in question["body"] and "accept" in question["body"]
    assert world.row(handoff_id)["status"] == handoff.ACCEPTED
    return handoff_id, foreign, question


def test_accept_continues_integration_from_the_foreign_head(world, adapters, delivered):
    handoff_id, foreign, question = _held_on_a_foreign_head(world)

    epic_answer(world, question, "accept")
    world.drive(5)

    assert status(world, question) == "consumed"
    assert world.row(handoff_id)["status"] == handoff.INTEGRATED
    head = world.head()
    assert world.ref() == head and head != foreign
    assert _git(world.repo, "merge-base", "--is-ancestor", foreign, head) == ""  # built on the foreign SHA
    moved = [e for e in world.events("head_moved") if e.get("question_id") == question["id"]]
    assert moved == [{"expected_head": foreign, "from": world.base, "contains_from": False,
                      "question_id": question["id"]}]
    assert world.run()["status"] == rd.DELIVERED and len(delivered) == 1


def test_resetting_the_branch_and_answering_retry_integrates_on_the_expected_head(world, adapters):
    handoff_id, _foreign, question = _held_on_a_foreign_head(world)
    _git(world.repo, "update-ref", REF, world.base)  # the owner resets the branch

    chat.answer_question(world.conn, world.run_id, "retry", question_id=question["id"])
    world.drive(4)

    assert world.row(handoff_id)["status"] == handoff.INTEGRATED
    assert world.ref() == world.head() == world.row(handoff_id)["candidate_commit"]
    assert len(world.integrate_actions()) == 2


def test_a_held_question_still_pending_holds_integration(world):
    handoff_id, _foreign, _question = _held_on_a_foreign_head(world)
    world.drive(3)
    assert len(world.integrate_actions()) == 1 and world.row(handoff_id)["status"] == handoff.ACCEPTED
    assert _git(world.repo, "rev-parse", BRANCH).strip() == world.ref()
