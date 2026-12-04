"""Status names each issue's real current phase, with per-card attempt numbers (hermes-agent-dkt.54).

From the 7.1 run: ``/epic status`` said an issue "waits on claim_unconfirmed" while it was in
review and verification, and attempt numbers were board-wide. These drive the real run step,
executor, handoff, verification and integration on a disposable repository (the delivery world of
4.2a, as the 4.3 tests do), one step at a time, and read the status text at each step.
"""

from __future__ import annotations

import json
import re

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_epic_run_chat as chat
from hermes_cli import kanban_epic_runs as runs
from hermes_cli import kanban_run_admission as adm
from hermes_cli import kanban_run_issue_status as st
from hermes_cli.kanban_run_cards import create_run_card
# The delivery world and its fixtures (4.2a), shared.
from tests.hermes_cli.test_kanban_run_delivery import (
    FEATURE, adapters, conn, installed, kanban_home, world,
)

pytestmark = pytest.mark.usefixtures("epic_beads_healthy")


def status_text(world) -> str:
    return chat.format_status(chat.chat_status(world.conn, world.run_id))


def line(world, issue_id: str) -> str:
    """The status line of one issue."""
    (found,) = [ln.strip() for ln in status_text(world).splitlines() if re.match(rf"\s+{re.escape(issue_id)}[ :(]", ln)]
    return found


def phase(world, issue_id: str) -> dict:
    (found,) = [i for i in st.issue_phases(world.conn, world.run_id) if i["issue_id"] == issue_id]
    return found


def burn_board_attempts(conn, n: int) -> None:
    """Attempts of another card first, so board-wide attempt ids no longer start at 1 for the run."""
    other = kb.create_task(conn, title="earlier work", assignee="worker")
    for _ in range(n):
        assert kb.claim_task(conn, other) is not None
        with kb.write_txn(conn):
            kb._end_run(conn, other, outcome="crashed", status="crashed")
            conn.execute("UPDATE tasks SET status = 'ready', claim_lock = NULL, current_run_id = NULL WHERE id = ?",
                         (other,))
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (other,))


def step(world, ex=None) -> None:
    """One executor pass (when given), then one run step."""
    if ex is not None:
        ex.poll_once()
        assert ex.wait_idle(30)
    runs.run_step(world.conn)


# --------------------------------------------------------------------------
# Acceptance: status during each phase names that phase; the first attempt shows as attempt 1
# --------------------------------------------------------------------------

def test_status_names_each_phase_as_an_issue_moves_through_the_run(world, adapters, monkeypatch):
    world.set_terms()
    burn_board_attempts(world.conn, 2)
    card = world.task_id
    world.add_requirement("ep-1.2")  # required, but its card is not made yet

    assert line(world, "ep-1.2").startswith("ep-1.2: waiting to start: no card yet")
    assert line(world, "ep-1.1").startswith(f"ep-1.1 (card {card}, attempt 1): waiting to start")

    # Running: the card's first attempt is attempt 1, whatever the board-wide attempt id is.
    task = world.start_attempt()
    assert task.current_run_id == 3
    assert line(world, "ep-1.1").startswith(f"ep-1.1 (card {card}, attempt 1): running")
    assert "heartbeat" in line(world, "ep-1.1")
    assert phase(world, "ep-1.1")["attempt"] == 1
    assert chat.chat_status(world.conn, world.run_id)["writers"][0]["card_attempt"] == 1
    admitted = [json.loads(e["payload"]) for e in runs.list_events(world.conn, world.run_id)
                if e["kind"] == adm.ADMITTED_EVENT]
    assert admitted[-1]["attempt"] == 3 and admitted[-1]["card_attempt"] == 1

    # Handed off: the worker saved its handoff; the runner commits it.
    for rel, text in FEATURE.items():
        (world.checkout / rel).parent.mkdir(parents=True, exist_ok=True)
        (world.checkout / rel).write_text(text)
    assert world.request()["ok"]
    assert line(world, "ep-1.1") == (f"ep-1.1 (card {card}, attempt 1): handed off: "
                                     "the runner commits its work once the worker exits")
    ex = world.executor()
    step(world)
    assert line(world, "ep-1.1") == f"ep-1.1 (card {card}, attempt 1): handed off: the runner is committing its work"

    # Verifying: the runner's commit is stamped and verification runs. The card is in review, and a
    # Beads claim that needs reconfirming before a retry does not make it "wait" on anything.
    monkeypatch.setitem(adm._CHECKS, "beads_claim",
                        (adm.CLAIM_UNCONFIRMED, lambda conn, member: f"{member['issue_id']} needs a fresh claim"))
    with kb.write_txn(world.conn):  # integration is held, so "accepted" shows before "integrating"
        runs.record_question(world.conn, world.run_id, "integration_held:test", "May I integrate?")
    step(world, ex)
    assert kb.get_task(world.conn, card).status == "review"
    text = status_text(world)
    assert f"ep-1.1 (card {card}, attempt 1): verifying: checking commit " in text
    assert "claim_unconfirmed" not in text and "Next: no issue is waiting." in text
    assert adm.parallelism_status(world.conn, world.run_id)["next_waiting"] is None

    # Accepted, waiting to integrate: verification passed; integration is held.
    step(world, ex)
    assert line(world, "ep-1.1").startswith(f"ep-1.1 (card {card}, attempt 1): accepted, waiting to integrate: ")
    assert line(world, "ep-1.1").endswith("passed verification; integration is held until a question is answered")
    assert "claim_unconfirmed" not in status_text(world)

    # Integrating: the hold is answered and the integrate action is reserved.
    with kb.write_txn(world.conn):
        world.conn.execute("UPDATE epic_run_questions SET status = 'consumed' WHERE run_id = ? AND question_key = ?",
                           (world.run_id, "integration_held:test"))
    step(world)
    assert line(world, "ep-1.1").startswith(f"ep-1.1 (card {card}, attempt 1): integrating: merging commit ")

    # Integrated, then done once its Beads issue is closed (what the release phase records).
    step(world, ex)
    head = world.head()
    assert line(world, "ep-1.1") == f"ep-1.1 (card {card}, attempt 1): integrated: integrated at {head[:12]}"
    with kb.write_txn(world.conn):
        runs._insert_event(world.conn, world.run_id, "beads_closed", {"issue_id": "ep-1.1", "closed": True})
    assert line(world, "ep-1.1") == (f"ep-1.1 (card {card}, attempt 1): done: "
                                     f"integrated at {head[:12]} and closed in Beads")
    assert "Done: ep-1.1." in status_text(world)


def test_status_names_parked_blocked_dropped_and_dependency_waits(world):
    from tests.hermes_cli.test_kanban_run_incomplete import add_card, park
    conn = world.conn
    burn_board_attempts(conn, 3)

    parked = add_card(world, "ep-1.2")
    park(world, parked)

    blocked = add_card(world, "ep-1.3")
    attempt = kb.claim_task(conn, blocked).current_run_id
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status = 'blocked', claim_lock = NULL WHERE id = ?", (blocked,))
        kb._end_run(conn, blocked, outcome="blocked_on_discovery", status="blocked", expected_run_id=attempt)
        conn.execute("INSERT INTO epic_run_handoffs (handoff_id, run_id, task_id, attempt_run_id, claim_lock, status, "
                     "reason, requested_at) VALUES ('rh_b', ?, ?, ?, 'lock', 'blocked', 'blocked on discovery d1', 1)",
                     (world.run_id, blocked, attempt))
        kb._append_event(conn, blocked, "blocked", {"reason": "blocked on discovery d1: the API needs a key"},
                         run_id=attempt)

    world.add_requirement("ep-1.4")
    with kb.write_txn(conn):
        conn.execute("UPDATE epic_run_requirements SET status = 'dropped' WHERE run_id = ? AND issue_id = 'ep-1.4'",
                     (world.run_id,))

    world.add_requirement("ep-1.5")
    dependant = create_run_card(conn, run_id=world.run_id, issue_id="ep-1.5", title="ep-1.5", assignee="worker",
                                parents=[world.task_id])

    assert line(world, "ep-1.2") == (f"ep-1.2 (card {parked}): parked: its charged attempts ran out without "
                                     "progress (2 in a row); last error: probe still fails")
    assert line(world, "ep-1.3") == (f"ep-1.3 (card {blocked}, attempt 1): blocked: "
                                     "blocked on discovery d1: the API needs a key")
    assert line(world, "ep-1.4") == "ep-1.4: dropped from scope"
    assert line(world, "ep-1.5") == (f"ep-1.5 (card {dependant}, attempt 1): waiting to start: "
                                     f"waiting on {world.task_id} (ready)")


def test_a_ready_retry_names_its_next_attempt_and_the_rejected_handoff(world):
    conn = world.conn
    burn_board_attempts(conn, 1)
    first = kb.claim_task(conn, world.task_id).current_run_id
    with kb.write_txn(conn):
        kb._end_run(conn, world.task_id, outcome="run_handoff", status="released", expected_run_id=first)
        conn.execute("UPDATE tasks SET status = 'ready', claim_lock = NULL, current_run_id = NULL WHERE id = ?",
                     (world.task_id,))
        conn.execute("INSERT INTO epic_run_handoffs (handoff_id, run_id, task_id, attempt_run_id, claim_lock, status, "
                     "reason, requested_at) VALUES ('rh_r', ?, ?, ?, 'lock', 'rejected', 'probe failed', 1)",
                     (world.run_id, world.task_id, first))
    text = line(world, "ep-1.1")
    assert text.startswith(f"ep-1.1 (card {world.task_id}, attempt 2): waiting to start: ")
    assert text.endswith("; attempt 1's handoff was rejected: probe failed")
