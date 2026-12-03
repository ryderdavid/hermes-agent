"""The owner abandons a run from its chat (hermes-agent-dkt.70).

Design Decision 9: one run holds the staging target "until delivery is complete or abandoned". These
tests drive ``/epic abandon`` through the chat command, then the real run step, executor, delivery
and end sweep on a disposable repository (only publish, deploy and smoke are fakes): abandoning
needs a confirmation, stops a running card, releases the staging hold so a waiting run deploys,
publishes nothing more, and lets the end sweep clean up. A delivered run cannot be abandoned.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_epic_run_chat as chat
from hermes_cli import kanban_epic_runs as runs
from hermes_cli import kanban_run_abandon as abandon
from hermes_cli import kanban_run_admission as adm
from hermes_cli import kanban_run_delivery as rd
from hermes_cli import kanban_run_end_cleanup as end
from hermes_cli.kanban_run_cards import create_run_card
from tests.hermes_cli.test_kanban_run_closeout import _branches, _clean_start, _messages, _record
from tests.hermes_cli.test_kanban_run_delivery import (CHECKOUT, FEATURE, OBSERVED, TARGET, _ready_run, adapters, conn,
                                                       installed, kanban_home, world)
from tests.hermes_cli.test_kanban_run_end_cleanup import _left, _settled, epic
from tests.hermes_cli.test_kanban_run_worker import add_worktree

pytestmark = pytest.mark.usefixtures("epic_beads_healthy")

CHAT = "chat-a"


def _own(world, kanban_home):
    """The run was started from chat ``CHAT``."""
    with kb.write_txn(world.conn):
        world.conn.execute("UPDATE epic_runs SET origin = ? WHERE id = ?",
                           (json.dumps({"session_id": CHAT, "home": str(kanban_home)}), world.run_id))


def _epic(kanban_home, args):
    return chat.run_command(args, session_ids={CHAT}, home=str(kanban_home),
                            boards=[("default", kb.kanban_db_path())])


def _running_card(world, issue_id="ep-1.2", name="t2"):
    """A second required issue whose card is running in its own recorded checkout."""
    world.add_requirement(issue_id)
    tid = create_run_card(world.conn, run_id=world.run_id, issue_id=issue_id, title=issue_id, assignee="alice")
    with kb.write_txn(world.conn):
        world.conn.execute("UPDATE tasks SET status = 'ready' WHERE id = ?", (tid,))
    task = kb.claim_task(world.conn, tid, claimer="worker")
    assert task is not None and kb.get_task(world.conn, tid).status == "running"
    checkout = add_worktree(world.repo, name, world.base)
    _record(world, tid, task.current_run_id, checkout, f"wt/{name}")
    return tid, checkout


# --------------------------------------------------------------------------
# Acceptance: abandon requires confirmation
# --------------------------------------------------------------------------

def test_abandon_requires_a_confirmation(world, kanban_home):
    world.set_terms()
    _own(world, kanban_home)
    rid = world.run_id

    # A stray "confirm" with no request before it ends nothing.
    assert "no abandon request is waiting" in _epic(kanban_home, f"abandon {rid} confirm")
    assert world.run()["ended_at"] is None

    preview = _epic(kanban_home, "abandon")
    assert f"/epic abandon {rid} confirm" in preview and "nothing was published" in preview
    assert (world.run()["status"], world.run()["ended_at"]) == ("active", None)  # the request changes nothing

    # Anything but an explicit confirm naming the run leaves it running.
    assert "Nothing was changed" in _epic(kanban_home, "abandon yes")
    assert "Name the run to confirm" in _epic(kanban_home, "abandon confirm")
    assert world.run()["ended_at"] is None

    # A request goes stale.
    with kb.write_txn(world.conn):
        world.conn.execute("UPDATE epic_run_events SET created_at = created_at - ? WHERE run_id = ? AND kind = ?",
                           (abandon.CONFIRM_SECONDS + 1, rid, abandon.REQUEST_EVENT))
    assert "no abandon request is waiting" in _epic(kanban_home, f"abandon {rid} confirm")
    assert world.run()["ended_at"] is None

    _epic(kanban_home, "abandon")
    reply = _epic(kanban_home, f"abandon {rid} confirm")
    assert f"Run {rid} (epic ep-1) is abandoned." in reply
    run = world.run()
    assert run["status"] == abandon.ABANDONED and run["ended_at"] is not None
    assert "no unfinished epic run" in _epic(kanban_home, "status")


def test_only_the_owner_may_abandon_from_an_api_chat(world, kanban_home, monkeypatch):
    from gateway import epic_run_chat as delivery
    world.set_terms()
    _own(world, kanban_home)
    monkeypatch.setattr(delivery, "_boards", lambda: [("default", kb.kanban_db_path())])
    runner = SimpleNamespace(session_authority=None)

    def epic_(text, may_control):
        return asyncio.run(delivery.handle_session_epic_command(runner, CHAT, text, may_control=may_control))
    assert epic_("/epic abandon", False).startswith("Only this chat's owner")
    assert runs.list_events(world.conn, world.run_id)[-1]["kind"] != abandon.REQUEST_EVENT
    assert "confirm" in epic_("/epic abandon", True)


# --------------------------------------------------------------------------
# Acceptance: abandoning an active run with a running card stops it, releases the staging hold
# (a second run waiting on the target proceeds) and triggers the end cleanup
# --------------------------------------------------------------------------

def test_abandon_stops_the_running_card_releases_staging_and_cleans_up(world, adapters, epic, kanban_home):
    _clean_start(world)
    world.set_terms(grant=True, criteria=(CHECKOUT, OBSERVED))
    _record(world, world.task_id, 1, world.checkout, "wt/t1")
    world.hand_off(FEATURE, rounds=6)
    assert [r.run_id for r in adapters.deployer.calls] == [world.run_id] and world.question("observation:")
    tid, second = _running_card(world)

    # A second run, ready to deliver to the same staging target, waits on this run's hold.
    other = _ready_run(world, "ep-2")
    world.drive(2)
    assert [r.run_id for r in adapters.deployer.calls] == [world.run_id]
    assert any(e["kind"] == "staging_target_held" for e in runs.list_events(world.conn, other))

    _own(world, kanban_home)
    preview = _epic(kanban_home, "abandon")
    assert f"stop ep-1.2 (card {tid})" in preview and f"staging target {TARGET} still runs" in preview
    reply = _epic(kanban_home, f"abandon {world.run_id} confirm")

    # One message: what was stopped and what remains.
    assert f"Stopped: ep-1.2 (card {tid})." in reply
    assert "staging hold is released" in reply and "nothing more is published or deployed" in reply
    assert "the published branch" in reply and "https://example.invalid/pr/7" in reply
    assert f"staging target {TARGET} still runs" in reply
    run = world.run()
    assert run["status"] == abandon.ABANDONED and run["ended_at"] is not None
    # The card is stopped through the durable cancellation path, and no claim path admits it.
    assert kb.get_task(world.conn, tid).status == "blocked" and adm._stopped(world.conn, tid)
    assert kb.claim_task(world.conn, tid) is None
    assert rd.staging_holder(world.conn, TARGET, other) is None

    for _ in range(4):
        world.drive(2)
        if runs.get_run(world.conn, other)["status"] == rd.DELIVERED:
            break
    # The waiting run deployed and delivered; the abandoned one published and deployed nothing more.
    assert [r.run_id for r in adapters.deployer.calls] == [world.run_id, other]
    assert runs.get_run(world.conn, other)["status"] == rd.DELIVERED
    assert [r.run_id for r in adapters.publisher.calls].count(world.run_id) == 1
    # The end sweep removed the abandoned run's checkouts and wt/ branches, and reported once.
    assert _left(world) == [] and not second.exists() and not world.checkout.exists()
    assert not {"wt/t1", "wt/t2"} & set(_branches(world.repo))
    assert len(_settled(world)) == 1
    (msg,) = _messages(world, end.MESSAGE_KEY)
    assert f"Run {world.run_id} ended (abandoned)" in msg["body"]
    assert world.run()["status"] == abandon.ABANDONED


def test_abandon_withdraws_steps_not_yet_run(world, kanban_home):
    world.set_terms()
    _own(world, kanban_home)
    with kb.write_txn(world.conn):
        world.conn.execute("INSERT INTO epic_run_actions (run_id, action_key, kind, status, inputs, reserved_at) "
                           "VALUES (?, 'publish:x', 'publish', 'reserved', '{}', 0)", (world.run_id,))
    _epic(kanban_home, "abandon")
    assert "Withdrawn before they ran: publish." in _epic(kanban_home, f"abandon {world.run_id} confirm")
    (publish,) = world.actions("publish")
    assert (publish["status"], publish["reason"]) == ("rejected", "run abandoned")


# --------------------------------------------------------------------------
# Acceptance: abandoning a delivered run is refused
# --------------------------------------------------------------------------

def test_abandoning_a_delivered_run_is_refused(world, adapters, kanban_home):
    world.set_terms()
    world.hand_off(FEATURE, rounds=5)
    run = world.run()
    assert run["status"] == rd.DELIVERED
    _own(world, kanban_home)

    reply = _epic(kanban_home, f"abandon {world.run_id}")
    assert "has already ended (delivered)" in reply and "nothing to abandon" in reply
    assert "no unfinished epic run" in _epic(kanban_home, "abandon")
    # A confirmation that races delivery is refused too.
    with kb.write_txn(world.conn):
        runs._insert_event(world.conn, world.run_id, abandon.REQUEST_EVENT, {"by": "chat"})
    assert "has already ended (delivered)" in abandon.confirm_abandon(world.conn, world.run_id)
    after = world.run()
    assert (after["status"], after["ended_at"]) == (rd.DELIVERED, run["ended_at"])
    assert not any(e["kind"] == abandon.ABANDONED_EVENT for e in runs.list_events(world.conn, world.run_id))
