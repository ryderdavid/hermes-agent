"""Answers that offer a scope change actually change scope (hermes-agent-dkt.60).

The elapsed-cap question offered "take it out of the run's scope", but its consumer only unblocked
the card. A "no" to a named observation left delivery open with no way to ask for a re-check. These
tests answer through the real ``/epic answer`` path (``kanban_epic_run_chat.run_command`` ->
``answer_question`` -> the ``chat_answers`` phase) and drive the real run step on the delivery
world (disposable repository, fake publish, deploy and smoke adapters).
"""

from __future__ import annotations

import json

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_epic_run_chat as chat
from hermes_cli import kanban_epic_runs as runs
from hermes_cli import kanban_run_admission as adm
from hermes_cli import kanban_run_delivery as rd
from hermes_cli import kanban_run_elapsed as ela
from hermes_cli import kanban_run_incomplete as inc
from hermes_cli import kanban_run_release as release
from hermes_cli.kanban_run_cards import create_run_card
from tests.hermes_cli import test_kanban_run_delivery as _delivery
from tests.hermes_cli.test_kanban_run_delivery import CHECKOUT, FEATURE, OBSERVED, DeliveryWorld
from tests.hermes_cli.test_kanban_run_incomplete import past_attempt, set_cap

pytestmark = pytest.mark.usefixtures("epic_beads_healthy")
conn, kanban_home, installed = _delivery.conn, _delivery.kanban_home, _delivery.installed
adapters, delivered = _delivery.adapters, _delivery.delivered

CHAT = "chat-dkt60"


@pytest.fixture
def world(conn, kanban_home, tmp_path, monkeypatch):
    w = DeliveryWorld(conn, kanban_home, tmp_path, monkeypatch)
    with kb.write_txn(w.conn):  # the run was started from this chat
        w.conn.execute("UPDATE epic_runs SET origin = ? WHERE id = ?",
                       (json.dumps({"session_id": CHAT, "home": str(kanban_home)}), w.run_id))
    try:
        yield w
    finally:
        w.close()


def epic(world, args, *, session=CHAT, reply_key=None):
    return chat.run_command(args, session_ids={session}, home=str(world.home),
                            boards=[("default", kb.kanban_db_path())], reply_key=reply_key)


def status_text(world):
    return epic(world, "status")


def requirement(world, issue_id):
    return world.conn.execute("SELECT * FROM epic_run_requirements WHERE run_id = ? AND issue_id = ?",
                              (world.run_id, issue_id)).fetchone()


def parked_with_a_dependant(world):
    """ep-1.1 is past its elapsed cap and parked; ep-1.3 depends on it."""
    terms = {"required": [{"issue_id": "ep-1.1", "criteria": []},
                          {"issue_id": "ep-1.3", "criteria": [], "depends_on": ["ep-1.1"]}]}
    with kb.write_txn(world.conn):
        world.conn.execute("UPDATE epic_runs SET terms = ? WHERE id = ?", (json.dumps(terms), world.run_id))
    set_cap(world, 3600)
    world.add_requirement("ep-1.3")
    dependant = create_run_card(world.conn, run_id=world.run_id, issue_id="ep-1.3", title="ep-1.3",
                                assignee="worker")
    kb.link_tasks(world.conn, world.task_id, dependant)
    past_attempt(world, world.task_id, 2 * 3600)
    world.drive(1)
    assert world.task().status == "blocked"
    (question,) = world.question(ela.QUESTION_PREFIX)
    assert "answer drop" in question["body"]
    assert release.readiness(world.conn, world.run_id)["ep-1.3"]["waiting_on"] == ["parked ep-1.1"]
    return question, dependant


# --------------------------------------------------------------------------
# Elapsed cap: "drop" takes the issue out of the required set
# --------------------------------------------------------------------------

def test_answering_drop_to_an_elapsed_cap_question_removes_the_issue_from_the_required_set(world):
    question, dependant = parked_with_a_dependant(world)

    reply = epic(world, f"answer {question['id']} drop it, we will do it later")
    assert reply.startswith(f"Answer recorded for question #{question['id']}"), reply
    world.drive(1)

    assert requirement(world, "ep-1.1")["status"] == rd.DROPPED
    assert [r["issue_id"] for r in rd.required_issues(world.conn, world.run_id)] == ["ep-1.3"]
    assert world.task().status == "archived"  # its card never gets a writer again
    assert inc.parked_issues(world.conn, world.run_id) == []
    # The same release as a closed-elsewhere drop: the dependant no longer waits on it.
    assert release.readiness(world.conn, world.run_id)["ep-1.3"] == {"ready": True, "waiting_on": []}
    kb.recompute_ready(world.conn)
    assert kb.get_task(world.conn, dependant).status == "ready"
    assert adm.check_claim(world.conn, dependant) is None
    # Recorded and visible.
    (event,) = [json.loads(e["payload"]) for e in runs.list_events(world.conn, world.run_id)
                if e["kind"] == "requirement_dropped"]
    assert event["issue_id"] == "ep-1.1" and event["question_id"] == question["id"]
    text = status_text(world)
    assert "Dropped from scope: ep-1.1; ep-1.3 no longer waits on it." in text
    assert "Waiting on parked" not in text
    # One writer per issue still holds: later steps create no new card for the dropped issue.
    world.drive(2)
    assert world.task().status == "archived"
    assert world.conn.execute("SELECT COUNT(*) FROM epic_run_requirements WHERE run_id = ? AND issue_id = 'ep-1.1'",
                              (world.run_id,)).fetchone()[0] == 1
    assert world.conn.execute("SELECT task_id FROM epic_run_requirements WHERE run_id = ? AND issue_id = 'ep-1.1'",
                              (world.run_id,)).fetchone()[0] == world.task_id


def test_any_other_answer_to_an_elapsed_cap_question_keeps_the_issue_in_scope(world):
    question, _dependant = parked_with_a_dependant(world)

    epic(world, f"answer {question['id']} don't drop it, give it another hour")
    world.drive(1)

    assert requirement(world, "ep-1.1")["status"] != rd.DROPPED
    assert world.task().status == "ready"  # only this card resumes, its clock restarted
    assert [r["issue_id"] for r in rd.required_issues(world.conn, world.run_id)] == ["ep-1.1", "ep-1.3"]
    assert release.readiness(world.conn, world.run_id)["ep-1.3"]["waiting_on"] == ["ep-1.1 is not integrated yet"]
    assert not any(e["kind"] == "requirement_dropped" for e in runs.list_events(world.conn, world.run_id))
    assert "Dropped from scope" not in status_text(world)


def test_a_dropped_issue_that_made_the_run_incomplete_returns_it_to_active(world, adapters, delivered):
    world.set_terms(grant=False)
    set_cap(world, 3600)
    world.add_requirement("ep-1.2")
    parked = create_run_card(world.conn, run_id=world.run_id, issue_id="ep-1.2", title="ep-1.2", assignee="worker")
    past_attempt(world, parked, 2 * 3600)
    world.hand_off(FEATURE, rounds=6)
    assert world.run()["status"] == inc.INCOMPLETE and adapters.publisher.calls == []
    (question,) = world.question(ela.QUESTION_PREFIX)

    epic(world, f"answer {question['id']} drop")
    world.drive(6)

    assert requirement(world, "ep-1.2")["status"] == rd.DROPPED
    run = world.run()
    assert run["status"] == rd.DELIVERED and [r.sha for r in adapters.publisher.calls] == [world.head()]
    ((_, payload),) = delivered
    assert (payload["required"], payload["dropped"]) == (["ep-1.1"], ["ep-1.2"])


# --------------------------------------------------------------------------
# Named observations: the owner can ask for a re-check on the same SHA
# --------------------------------------------------------------------------

def unconfirmed_observation(world):
    world.set_terms(grant=False, criteria=(CHECKOUT, OBSERVED))
    world.hand_off(FEATURE, rounds=5)
    (question,) = world.question("observation:")
    epic(world, f"answer {question['id']} no, it shows a blank page")
    world.drive(2)
    assert world.run()["status"] == "active"
    return question


def test_epic_answer_recheck_asks_an_unconfirmed_observation_again_on_the_same_sha(world, adapters, delivered):
    question = unconfirmed_observation(world)
    head = world.head()
    (blocker,) = [m for m in world.conn.execute("SELECT body FROM epic_run_messages WHERE run_id = ? AND kind = 'blocker'",
                                                (world.run_id,))]
    assert f"/epic answer {question['id']} recheck" in blocker["body"]

    reply = epic(world, f"answer {question['id']} recheck", reply_key="msg-1")
    assert reply.startswith(f"Re-check requested for question #{question['id']}"), reply
    world.drive(1)

    old, again = world.question("observation:")
    assert old["id"] == question["id"] and old["status"] == "consumed"
    assert again["question_key"] == f"observation:{head}:ep-1.1#c3:recheck1"
    assert again["status"] == "pending" and head in again["body"] and again["issue_id"] == "ep-1.1"
    assert f"#{again['id']} (issue ep-1.1): Named observation" in status_text(world)  # visible in status
    assert any(e["kind"] == rd.OBSERVATION_RECHECK_EVENT for e in runs.list_events(world.conn, world.run_id))
    assert delivered == []

    # The same reply delivered again asks nothing more.
    reply = epic(world, f"answer {question['id']} recheck", reply_key="msg-1")
    assert f"already asked again as #{again['id']}" in reply
    world.drive(1)
    assert len(world.question("observation:")) == 2

    # Confirmed on the re-check: delivered, with the re-check's answer.
    epic(world, f"answer {again['id']} yes, it renders now")
    world.drive(3)
    assert world.run()["status"] == rd.DELIVERED
    ((_, payload),) = delivered
    assert [(o["criterion_id"], o["question_id"]) for o in payload["observations"]] == [("ep-1.1#c3", again["id"])]


def test_no_recheck_without_asking_or_after_the_run_moved_on(world, adapters, delivered):
    question = unconfirmed_observation(world)
    world.drive(2)
    assert len(world.question("observation:")) == 1  # a "no" alone asks nothing again

    # Any answer other than a re-check to the answered question changes nothing.
    assert "already answered" in epic(world, f"answer {question['id']} still blank")
    # A re-check asked after the run moved to another revision does not re-ask the old one.
    moved = world.commit_on_branch(files={"notes.txt": "a sibling's note\n"})
    reply = epic(world, f"answer {question['id']} recheck")
    assert "has moved on" in reply and moved[:12] in reply
    assert not any(e["kind"] == rd.OBSERVATION_RECHECK_EVENT for e in runs.list_events(world.conn, world.run_id))
    assert [q["question_key"] for q in world.question("observation:")] == [question["question_key"]]
