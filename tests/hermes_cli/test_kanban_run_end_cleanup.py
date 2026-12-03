"""Every run end cleans up, not only delivery (hermes-agent-dkt.66).

dkt.55's closeout ran only before a run was delivered, so a run that ended any other way (cancelled,
abandoned, ended while incomplete) kept every attempt checkout and ``wt/`` branch. These tests drive
the real run step and executor on a disposable repository: an ended run's own recorded checkouts and
``wt/`` branches go, a checkout that does not match its record is left and reported, the sweep waits
for a live worker, settles once, and never reads or asks about the epic.
"""

from __future__ import annotations

import json

import pytest

from gateway import epic_run_closeout as gw_closeout
from gateway.epic_run_executor import DEFAULT_OBSERVERS, DEFAULT_REGISTRY
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_epic_runs as runs
from hermes_cli import kanban_run_closeout as closeout
from hermes_cli import kanban_run_delivery as rd
from hermes_cli import kanban_run_end_cleanup as end
from hermes_cli import kanban_run_incomplete as inc
from tests.hermes_cli.test_kanban_run_closeout import (EpicReader, _beads_writes, _branches, _clean_start,
                                                       _messages, _record, _status)
from tests.hermes_cli.test_kanban_run_delivery import FEATURE, adapters, conn, installed, kanban_home, world
from tests.hermes_cli.test_kanban_run_incomplete import park
from tests.hermes_cli.test_kanban_run_worker import _git, add_worktree

pytestmark = pytest.mark.usefixtures("epic_beads_healthy")


@pytest.fixture
def epic(adapters):
    reader = EpicReader()
    gw_closeout.install(epic_reader=reader)
    yield reader
    DEFAULT_REGISTRY.unregister(closeout.CLOSEOUT_KIND)
    DEFAULT_OBSERVERS.unregister(closeout.CLOSEOUT_KIND)


def _end(world, status):
    """End the run the way any end path does: a terminal status and ``ended_at``."""
    with kb.write_txn(world.conn):
        assert world.conn.execute("UPDATE epic_runs SET status = ?, ended_at = 1 WHERE id = ? AND ended_at IS NULL",
                                  (status, world.run_id)).rowcount == 1


def _two_attempts(world):
    """A failed first attempt (its checkout keeps the worker's unfinished edit) and the current one."""
    failed = add_worktree(world.repo, f"{world.task_id}-r1", world.base)
    (failed / "half-done.txt").write_text("unfinished\n")
    _record(world, world.task_id, 1, failed, f"wt/{world.task_id}-r1")
    _record(world, world.task_id, 2, world.checkout, "wt/t1")
    return failed


def _left(world):
    """Recorded checkouts and wt/ branches of the run that still exist."""
    return closeout.leftovers({"repo": str(world.repo),
                               "checkouts": closeout.recorded_checkouts(world.conn, world.run_id)})


def _end_rounds(world):
    return [a for a in world.actions(closeout.CLOSEOUT_KIND) if a["action_key"].startswith(runs.END_CLEANUP_PREFIX)]


def _settled(world):
    return [json.loads(e["payload"]) for e in runs.list_events(world.conn, world.run_id)
            if e["kind"] == runs.END_SETTLED_EVENT]


def _assert_epic_untouched(world, epic):
    assert epic.calls == []  # never read
    assert _messages(world, closeout.EPIC_MESSAGE_KEY) == []  # never asked about
    assert all(runs.action_inputs(a).get("issue_id") != "ep-1" for a in world.actions("close"))  # never closed


# --------------------------------------------------------------------------
# Acceptance: a cancelled run and an ended-incomplete run leave no wt/ branch and no recorded checkout
# --------------------------------------------------------------------------

def test_a_cancelled_run_leaves_no_wt_branches_and_no_recorded_checkouts(world, epic):
    _clean_start(world)
    world.set_terms()
    failed = _two_attempts(world)
    _beads_writes(world)
    world.drive(1)
    assert len(_branches(world.repo)) == 2 and _end_rounds(world) == []  # nothing goes while the run lives

    _end(world, "cancelled")
    world.drive(2)

    assert _branches(world.repo) == [] and _left(world) == []
    assert not failed.exists() and not world.checkout.exists()
    assert _status(world.repo) == ""  # the run's Beads lines went to the run folder, like delivery
    archived = [json.loads(line) for line in open(closeout._archive_path(world.conn, world.run_id))]
    assert [a["actor"] for a in archived] == [f"hermes-epic-run/{world.run_id}"]
    (msg,) = _messages(world, end.MESSAGE_KEY)
    assert f"Run {world.run_id} ended (cancelled)" in msg["body"]
    assert "no attempt checkout or wt/ branch of this run is left" in msg["body"]
    assert len(_settled(world)) == 1 and world.run()["status"] == "cancelled"
    _assert_epic_untouched(world, epic)


def test_an_ended_incomplete_run_leaves_no_wt_branches_and_no_recorded_checkouts(world, epic):
    _clean_start(world)
    world.set_terms()
    failed = _two_attempts(world)
    park(world, world.task_id)
    world.drive(2)
    run = world.run()
    assert run["status"] == inc.INCOMPLETE and run["ended_at"] is None
    # Incomplete is not an end: the parked issue keeps its last evidence (1.6, Decision 10).
    assert (failed / "half-done.txt").is_file() and len(_branches(world.repo)) == 2
    assert _end_rounds(world) == []

    _end(world, inc.INCOMPLETE)  # the owner ends it as it stands
    world.drive(2)

    assert _branches(world.repo) == [] and _left(world) == []
    assert not failed.exists() and not world.checkout.exists()
    (msg,) = _messages(world, end.MESSAGE_KEY)
    assert f"ended ({inc.INCOMPLETE})" in msg["body"]
    _assert_epic_untouched(world, epic)


# --------------------------------------------------------------------------
# A checkout that does not match its record is left alone and reported
# --------------------------------------------------------------------------

def test_a_mismatched_checkout_is_left_and_reported(world, epic):
    world.set_terms()
    _record(world, world.task_id, 1, world.checkout, "wt/t1")
    # Recorded on wt/t1-r2, but the folder is now on someone else's branch.
    moved = add_worktree(world.repo, "other", world.base)
    _git(world.repo, "branch", "wt/t1-r2", world.base)
    _record(world, world.task_id, 2, moved, "wt/t1-r2")
    # Recorded on wt/t1-r3, but the folder is a detached HEAD.
    detached = world.repo / ".worktrees" / "detached"
    _git(world.repo, "worktree", "add", "-q", "--detach", str(detached), world.base)
    _git(world.repo, "branch", "wt/t1-r3", world.base)
    _record(world, world.task_id, 3, detached, "wt/t1-r3")

    _end(world, "abandoned")
    world.drive(3)

    assert not world.checkout.exists() and "wt/t1" not in _branches(world.repo)  # the matching one goes
    assert moved.is_dir() and detached.is_dir()  # the others stay, and so do their branches
    assert {"wt/other", "wt/t1-r2", "wt/t1-r3"} <= set(_branches(world.repo))
    (round_,) = _end_rounds(world)  # refused, not retried: a retry would refuse them the same way
    assert round_["outcome"] == "failed"
    (msg,) = _messages(world, end.MESSAGE_KEY)
    assert "left alone because they do not match the run's record" in msg["body"]
    assert "not wt/t1-r2" in msg["body"] and "a detached HEAD" in msg["body"]
    (settled,) = _settled(world)
    assert len(settled["refused"]) == 2


# --------------------------------------------------------------------------
# Idempotent; waits for a live worker; delivery keeps its own closeout
# --------------------------------------------------------------------------

def test_the_end_cleanup_is_idempotent(world, epic):
    world.set_terms()
    _two_attempts(world)
    _end(world, "cancelled")
    world.drive(2)
    assert _branches(world.repo) == []
    world.drive(3)  # later steps: nothing new
    assert len(_end_rounds(world)) == 1 and len(_settled(world)) == 1 and len(_messages(world, end.MESSAGE_KEY)) == 1
    assert world.run()["id"] not in runs._runs_needing_step(world.conn)
    # Still stepped later for some other action of the run (a late unknown outcome): no second sweep.
    with kb.write_txn(world.conn):
        world.conn.execute("INSERT INTO epic_run_actions (run_id, action_key, kind, status, outcome, inputs, "
                           "reserved_at) VALUES (?, 'commit:late', 'commit', 'unknown', 'unknown', '{}', 0)",
                           (world.run_id,))
    assert world.run()["id"] in runs._runs_needing_step(world.conn)
    runs.run_step(world.conn)
    assert len(_end_rounds(world)) == 1 and len(_settled(world)) == 1
    # Running the cleanup itself again changes nothing and still succeeds.
    inputs = runs.action_inputs(_end_rounds(world)[0])
    outcome, result, _ = closeout.run_closeout(inputs, epic_reader=epic)
    assert outcome == "succeeded" and result["removed_checkouts"] == [] and result["removed_branches"] == []


def test_the_end_cleanup_waits_for_a_live_worker(world, epic):
    world.set_terms()
    _record(world, world.task_id, 1, world.checkout, "wt/t1")
    world.start_attempt()  # a worker is running in the checkout
    _end(world, "cancelled")
    world.drive(2)
    assert world.checkout.is_dir() and _end_rounds(world) == [] and _settled(world) == []

    with kb.write_txn(world.conn):  # the worker exits; its card is no longer running
        world.conn.execute("UPDATE tasks SET status = 'blocked', claim_lock = NULL WHERE id = ?", (world.task_id,))
    world.drive(2)
    assert not world.checkout.exists() and _branches(world.repo) == [] and len(_settled(world)) == 1


def test_a_failing_end_cleanup_retries_then_reports_once(world, epic, monkeypatch):
    world.set_terms()
    _record(world, world.task_id, 1, world.checkout, "wt/t1")
    real = closeout._git

    def refusing(repo, *args):
        if args[:2] == ("worktree", "remove"):
            return type("P", (), {"returncode": 1, "stdout": "", "stderr": "locked"})()
        return real(repo, *args)

    monkeypatch.setattr(closeout, "_git", refusing)
    monkeypatch.setattr(rd, "RETRY_SECONDS", 0)
    _end(world, "cancelled")
    world.drive(rd.MAX_ROUNDS + 3)
    rounds = _end_rounds(world)
    assert len(rounds) == rd.MAX_ROUNDS and all(r["outcome"] == "failed" for r in rounds)
    (msg,) = _messages(world, end.MESSAGE_KEY)
    assert "could not finish" in msg["body"] and "locked" in msg["body"] and "wt/t1" in msg["body"]
    assert runs.list_questions(world.conn, world.run_id) == []  # an ended run asks nothing
    assert len(_settled(world)) == 1


def test_a_delivered_run_is_settled_by_its_own_closeout(world, epic):
    world.set_terms()
    _record(world, world.task_id, 1, world.checkout, "wt/t1")
    world.hand_off(FEATURE, rounds=6)
    world.drive(1)
    assert world.run()["status"] == rd.DELIVERED and _branches(world.repo) == []
    assert _end_rounds(world) == [] and len(world.actions(closeout.CLOSEOUT_KIND)) == 1
    assert _settled(world) == [{"by": "delivery"}] and _messages(world, end.MESSAGE_KEY) == []


def test_an_end_cleanup_action_is_claimed_only_after_the_run_ended(world):
    world.set_terms()
    with kb.write_txn(world.conn):
        world.conn.execute(
            "INSERT INTO epic_run_actions (run_id, action_key, kind, status, inputs, reserved_at) "
            "VALUES (?, ?, 'closeout', 'reserved', '{}', 0)", (world.run_id, end.end_key(1)))
    runs.set_run_status(world.conn, world.run_id, "paused")
    assert runs.claim_actions(world.conn, kinds={"closeout"}) == []  # paused, not ended
    _end(world, "abandoned")
    (claimed,) = runs.claim_actions(world.conn, kinds={"closeout"})
    assert claimed["action_key"] == end.end_key(1)


# --------------------------------------------------------------------------
# hermes-agent-dkt.71: an ended run's never-claimed steps are withdrawn, whatever way it ended
# --------------------------------------------------------------------------

def _reserve(world, key, kind):
    with kb.write_txn(world.conn):
        return world.conn.execute(
            "INSERT INTO epic_run_actions (run_id, action_key, kind, status, inputs, reserved_at) "
            "VALUES (?, ?, ?, 'reserved', '{}', 0)", (world.run_id, key, kind)).lastrowid


def _action(world, action_id):
    return world.conn.execute("SELECT * FROM epic_run_actions WHERE id = ?", (action_id,)).fetchone()


@pytest.mark.parametrize("status", ["cancelled", "incomplete", "delivered"])
def test_an_ended_run_withdraws_its_reserved_steps_the_executor_can_no_longer_claim(world, epic, status):
    world.set_terms()
    publish = _reserve(world, "publish:old", "publish")
    health = _reserve(world, runs.BEADS_HEALTH_OBSERVE_PREFIX + "late", "observe")
    settle = _reserve(world, runs.SETTLE_OBSERVE_PREFIX + "999:1", "observe")
    _end(world, status)
    assert runs.claim_actions(world.conn, kinds={"publish", "observe"}) == []  # nothing can claim them now

    runs.run_step(world.conn)

    for action_id, kind in ((publish, "publish"), (health, "observe")):
        row = _action(world, action_id)
        assert row["status"] == "rejected" and row["reason"] == f"run ended ({status}) before it ran"
        (event,) = [json.loads(e["payload"]) for e in runs.list_events(world.conn, world.run_id)
                    if e["kind"] == "action_rejected" and e["action_id"] == action_id]
        assert event == {"kind": kind, "reason": f"run ended ({status}) before it ran", "withdrawn": True}
    # A settle observation records a real effect whatever the run's state; it stays claimable.
    assert _action(world, settle)["status"] == "reserved"
    assert world.conn.execute("SELECT COUNT(*) FROM epic_run_actions WHERE run_id = ? AND status = 'reserved' "
                              "AND action_key NOT LIKE ? AND action_key NOT LIKE ?",
                              (world.run_id, runs.SETTLE_OBSERVE_PREFIX + "%",
                               runs.END_CLEANUP_PREFIX + "%")).fetchone()[0] == 0


def test_a_paused_run_keeps_its_reserved_steps(world, epic):
    world.set_terms()
    publish = _reserve(world, "publish:old", "publish")
    runs.set_run_status(world.conn, world.run_id, "paused")
    runs.run_step(world.conn)
    assert _action(world, publish)["status"] == "reserved"  # not ended: claimable again once active
