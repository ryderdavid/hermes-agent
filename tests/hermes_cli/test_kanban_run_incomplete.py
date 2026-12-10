"""Incomplete runs publish and deploy nothing (hermes-agent-dkt.24, task 4.3).

Spec: beads-epic-runner design Decision 10 and the requirement "A parked requirement blocks
delivery". These drive the real run step, executor, handoff, verification, integration, final
combined check and delivery phase on a disposable repository (the delivery world of 4.2a). Only the
publish, deploy and smoke adapters are fakes.
"""

from __future__ import annotations

import json
import time

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_epic_run_chat as chat
from hermes_cli import kanban_epic_runs as runs
from hermes_cli import kanban_run_admission as adm
from hermes_cli import kanban_run_checkouts as rco
from hermes_cli import kanban_run_delivery as rd
from hermes_cli import kanban_run_elapsed as ela
from hermes_cli import kanban_run_incomplete as inc
from hermes_cli import kanban_run_release as release
from hermes_cli.kanban_run_cards import create_run_card
# The delivery world and its fixtures (4.2a), shared.
from tests.hermes_cli.test_kanban_run_delivery import (
    FEATURE, adapters, conn, delivered, installed, kanban_home, world,
)

pytestmark = pytest.mark.usefixtures("epic_beads_healthy")


def add_card(world, issue_id: str) -> str:
    world.add_requirement(issue_id)
    return create_run_card(world.conn, run_id=world.run_id, issue_id=issue_id, title=issue_id, assignee="worker")


def park(world, task_id: str) -> None:
    """What the budget does when an issue's charged attempts run out without progress (1.5, 3.2)."""
    with kb.write_txn(world.conn):
        assert world.conn.execute("UPDATE tasks SET status = 'blocked' WHERE id = ?", (task_id,)).rowcount == 1
        kb._append_event(world.conn, task_id, "gave_up", {
            "failures": 2, "effective_limit": 5, "attempts_without_progress": 2, "error": "probe still fails",
            "sticky": True, "budget_exhausted": True})


def blockers(world) -> list:
    return world.conn.execute("SELECT * FROM epic_run_messages WHERE run_id = ? AND kind = 'blocker' ORDER BY id",
                              (world.run_id,)).fetchall()


def status_text(world) -> str:
    return chat.format_status(chat.chat_status(world.conn, world.run_id))


def delivery_actions(world) -> list:
    return [a for a in world.actions() if a["kind"] in ("publish", "deploy", "smoke")]


# --------------------------------------------------------------------------
# Acceptance: with deploy granted and one required issue parked, nothing is published or deployed
# --------------------------------------------------------------------------

def test_a_parked_required_issue_with_deploy_granted_publishes_and_deploys_nothing(world, adapters, delivered):
    world.set_terms(grant=True)
    parked = add_card(world, "ep-1.2")
    park(world, parked)

    # The independent issue keeps running: the run stays active, and says what it waits on.
    world.start_attempt()
    world.drive(2)
    assert world.run()["status"] == "active" and blockers(world) == []
    assert "Waiting on parked ep-1.2" in status_text(world)

    for rel, text in FEATURE.items():
        (world.checkout / rel).write_text(text)
    assert world.request()["ok"]
    world.drive(6)
    head = world.head()
    assert world.conn.execute("SELECT integrated_sha FROM epic_run_requirements WHERE run_id = ? AND "
                              "issue_id = 'ep-1.1'", (world.run_id,)).fetchone()[0] == head

    # Nothing outstanding and ep-1.2 parked: incomplete, and nothing published or deployed.
    assert world.run()["status"] == inc.INCOMPLETE and world.run()["ended_at"] is None
    assert delivery_actions(world) == [] and world.final_checks() == []
    assert adapters.publisher.calls == [] and adapters.deployer.calls == [] and delivered == []
    # 4.2a's blockers name the parked issue; it stays required and is not counted as dropped.
    (blocker,) = rd.publish_blockers(world.conn, world.run())
    assert blocker.startswith("ep-1.2 is parked: its charged attempts ran out without progress")
    assert [r["issue_id"] for r in rd.required_issues(world.conn, world.run_id)] == ["ep-1.1", "ep-1.2"]

    # One blocker message: the integrated SHA, the parked issue with why, and the decision needed.
    (message,) = blockers(world)
    body = message["body"]
    assert head in body and f"waiting on parked ep-1.2 (card {parked})" in body
    assert "charged attempts ran out without progress" in body and "probe still fails" in body
    assert "Decision needed for ep-1.2" in body and f"unblock card {parked}" in body
    assert "nothing is published or deployed" in body

    text = status_text(world)
    assert f"is {inc.INCOMPLETE}" in text and "Incomplete: nothing is published or deployed" in text
    assert f"Waiting on parked ep-1.2 (card {parked}): its charged attempts ran out without progress" in text

    # Later ticks change nothing and repeat nothing.
    world.drive(3)
    assert len(blockers(world)) == 1 and delivery_actions(world) == [] and adapters.publisher.calls == []
    assert len([e for e in runs.list_events(world.conn, world.run_id) if e["kind"] == inc.INCOMPLETE_EVENT]) == 1


# --------------------------------------------------------------------------
# One message per change of condition; a return to active leads to normal delivery
# --------------------------------------------------------------------------

def test_unblocking_returns_the_run_to_active_and_delivery_proceeds(world, adapters, delivered):
    world.set_terms(grant=True)
    parked = add_card(world, "ep-1.2")
    park(world, parked)
    world.hand_off(FEATURE, rounds=6)
    head = world.head()
    assert world.run()["status"] == inc.INCOMPLETE and len(blockers(world)) == 1

    # The owner unblocks the parked card. Admission refuses it until the run is active again.
    assert kb.unblock_task(world.conn, parked)
    assert adm.check_claim(world.conn, parked).reason == adm.RUN_NOT_ACTIVE
    world.drive(1)
    assert world.run()["status"] == "active"
    assert adm.check_claim(world.conn, parked) is None
    (notice,) = [m for m in world.conn.execute("SELECT * FROM epic_run_messages WHERE run_id = ? AND kind = 'notice'",
                                               (world.run_id,))]
    assert "active again" in notice["body"]
    assert "Waiting on parked" not in status_text(world)

    # It is parked again: a new condition, so one new blocker message.
    park(world, parked)
    world.drive(2)
    assert world.run()["status"] == inc.INCOMPLETE and len(blockers(world)) == 2
    assert delivery_actions(world) == [] and adapters.publisher.calls == []

    # Unblocked again, it runs and is integrated: delivery proceeds normally on the integrated SHA.
    assert kb.unblock_task(world.conn, parked)
    world.drive(1)
    assert world.run()["status"] == "active"
    with kb.write_txn(world.conn):
        world.conn.execute("UPDATE epic_run_requirements SET status = 'integrated', integrated_sha = ? "
                           "WHERE run_id = ? AND issue_id = 'ep-1.2'", (head, world.run_id))
        world.conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (parked,))
    world.drive(5)  # one more round for the closeout (hermes-agent-dkt.55)

    assert [r.sha for r in adapters.publisher.calls] == [head]
    assert [(r.sha, r.staging_target) for r in adapters.deployer.calls] == [(head, "practice-staging")]
    run = world.run()
    assert (run["status"], run["ended_at"] is not None) == (rd.DELIVERED, True)
    ((_, payload),) = delivered
    assert (payload["required"], payload["dropped"], payload["deployed"]) == (["ep-1.1", "ep-1.2"], [], True)
    assert len(blockers(world)) == 2


# --------------------------------------------------------------------------
# Dependants and the chat
# --------------------------------------------------------------------------

def test_a_dependant_shows_waiting_on_parked(world):
    terms = {"required": [{"issue_id": "ep-1.1", "criteria": []},
                          {"issue_id": "ep-1.3", "criteria": [], "depends_on": ["ep-1.1"]}]}
    with kb.write_txn(world.conn):
        world.conn.execute("UPDATE epic_runs SET terms = ? WHERE id = ?", (json.dumps(terms), world.run_id))
    world.add_requirement("ep-1.3")
    park(world, world.task_id)

    assert release.readiness(world.conn, world.run_id)["ep-1.3"]["waiting_on"] == ["parked ep-1.1"]
    dependant = create_run_card(world.conn, run_id=world.run_id, issue_id="ep-1.3", title="ep-1.3",
                                assignee="worker")
    refusal = adm.check_claim(world.conn, dependant)
    assert (refusal.reason, refusal.detail) == (adm.DEPENDENCY, "waiting on parked ep-1.1")


def test_chat_pause_on_an_incomplete_run_explains_the_wait(world):
    runs.set_run_status(world.conn, world.run_id, inc.INCOMPLETE)
    reply = chat.set_status_from_chat(world.conn, world.run_id, "paused")
    assert "incomplete" in reply and "parked" in reply
    assert world.run()["status"] == inc.INCOMPLETE


# --------------------------------------------------------------------------
# The elapsed-time cap parks an issue (hermes-agent-dkt.48)
# --------------------------------------------------------------------------

def set_cap(world, seconds: int) -> None:
    terms = json.loads(world.run()["terms"])
    terms["card_limits"] = {"issue_elapsed_cap_seconds": seconds}
    with kb.write_txn(world.conn):
        world.conn.execute("UPDATE epic_runs SET terms = ? WHERE id = ?", (json.dumps(terms), world.run_id))


def past_attempt(world, task_id: str, seconds_ago: int) -> None:
    """An attempt that started ``seconds_ago`` and was reclaimed after a confirmed restart: free for
    the budget, but its wall time counts toward the cap."""
    started = int(time.time()) - seconds_ago
    with kb.write_txn(world.conn):
        world.conn.execute("INSERT INTO task_runs (task_id, status, started_at, ended_at, outcome) "
                           "VALUES (?, 'released', ?, ?, 'reclaimed')", (task_id, started, started + 60))


def test_an_issue_past_its_elapsed_cap_parks_with_a_reason_and_a_question(world):
    world.set_terms()
    set_cap(world, 3600)
    past_attempt(world, world.task_id, 2 * 3600)
    other = add_card(world, "ep-1.2")
    past_attempt(world, other, 600)  # under its cap
    assert world.task().status == "ready"

    world.drive(1)
    assert world.task().status == "blocked"
    (event,) = world.events("blocked", world.task_id)
    assert event["elapsed_cap"] is True and event["cap_seconds"] == 3600 and event["elapsed_seconds"] >= 2 * 3600
    assert "its elapsed-time cap of 1h 00m was reached: 2h" in event["reason"]
    (question,) = world.question(ela.QUESTION_PREFIX)
    assert (question["status"], question["task_id"], question["issue_id"]) == ("pending", world.task_id, "ep-1.1")
    assert "is parked" in question["body"] and "another 1h 00m" in question["body"]
    (parked,) = inc.parked_issues(world.conn, world.run_id)
    assert parked["issue_id"] == "ep-1.1" and parked["why"].startswith("its elapsed-time cap of 1h 00m was reached")
    assert f"question #{question['id']} waits for your answer" in parked["why"]
    assert f"Waiting on parked ep-1.1 (card {world.task_id}): its elapsed-time cap" in status_text(world)

    # The independent issue under its cap continues, so the run stays active.
    assert kb.get_task(world.conn, other).status == "ready" and world.run()["status"] == "active"

    # The park is sticky: later steps and promotion leave it blocked, and ask nothing more.
    world.drive(2)
    kb.recompute_ready(world.conn)
    assert world.task().status == "blocked" and len(world.question(ela.QUESTION_PREFIX)) == 1

    # The owner's answer resumes only that card and restarts the issue's clock: it is not parked again.
    assert chat.answer_question(world.conn, world.run_id, "give it another hour",
                                question_id=question["id"])["outcome"] == "applied"
    world.drive(2)
    assert world.task().status == "ready"
    assert len(world.question(ela.QUESTION_PREFIX)) == 1 and len(world.events("blocked", world.task_id)) == 1


# --------------------------------------------------------------------------
# A dropped prerequisite stops blocking its dependants (hermes-agent-dkt.48)
# --------------------------------------------------------------------------

def test_a_dependant_of_a_dropped_prerequisite_becomes_ready_and_status_says_so(world):
    terms = {"required": [{"issue_id": "ep-1.1", "criteria": []},
                          {"issue_id": "ep-1.3", "criteria": [], "depends_on": ["ep-1.1"]}]}
    with kb.write_txn(world.conn):
        world.conn.execute("UPDATE epic_runs SET terms = ? WHERE id = ?", (json.dumps(terms), world.run_id))
    world.add_requirement("ep-1.3")
    dependant = create_run_card(world.conn, run_id=world.run_id, issue_id="ep-1.3", title="ep-1.3",
                                assignee="worker")
    kb.link_tasks(world.conn, world.task_id, dependant)  # the board carries the Beads dependency
    assert release.readiness(world.conn, world.run_id)["ep-1.3"]["waiting_on"] == ["ep-1.1 is not integrated yet"]
    assert adm.check_claim(world.conn, dependant).reason == adm.DEPENDENCY
    assert [r["issue_id"] for r in rco.prerequisites(world.conn, dependant, world.run_id)] == ["ep-1.1"]

    # ep-1.1 was closed outside the run, and the owner drops it from the required set.
    with kb.write_txn(world.conn):
        qid, _ = runs.record_question(world.conn, world.run_id, f"{rd.CLOSED_ELSEWHERE_PREFIX}ep-1.1:1",
                                      "Verify, re-run or drop?", task_id=world.task_id, issue_id="ep-1.1")
    chat.answer_question(world.conn, world.run_id, "drop", question_id=qid)
    world.drive(1)
    assert world.conn.execute("SELECT status FROM epic_run_requirements WHERE run_id = ? AND issue_id = 'ep-1.1'",
                              (world.run_id,)).fetchone()[0] == rd.DROPPED
    assert world.task().status == "archived"

    # The dependant no longer waits on it: ready by every path, and its checkout does not wait either.
    assert release.readiness(world.conn, world.run_id)["ep-1.3"] == {"ready": True, "waiting_on": []}
    assert release.dropped_prerequisites(world.conn, world.run(), "ep-1.3") == ["ep-1.1"]
    kb.recompute_ready(world.conn)
    assert kb.get_task(world.conn, dependant).status == "ready"
    assert adm.check_claim(world.conn, dependant) is None
    assert rco.prerequisites(world.conn, dependant, world.run_id) == []

    text = status_text(world)
    assert "Dropped from scope: ep-1.1; ep-1.3 no longer waits on it." in text
    assert "Done: none." in text  # its archived card is not counted as done
