"""Cleaning up after delivery (hermes-agent-dkt.55).

From 7.1: after delivery the app repository kept every attempt's ``wt/<task>-r<n>`` branch, its
``.beads/interactions.jsonl`` was left modified by the run's own Beads writes, and the epic stayed
open with no word. These tests drive the real run step and executor on a disposable repository:
a delivered run leaves no ``wt/`` branch and a clean working tree, a failed attempt's checkout is
kept until the run ends, and the run asks once about closing the epic and never closes it.
"""

from __future__ import annotations

import json

import pytest

from gateway import epic_run_closeout as gw_closeout
from gateway.epic_run_executor import DEFAULT_OBSERVERS, DEFAULT_REGISTRY
from hermes_cli import kanban_epic_runs as runs
from hermes_cli import kanban_run_checkouts as rco
from hermes_cli import kanban_run_closeout as closeout
from hermes_cli import kanban_run_delivery as rd
from tests.hermes_cli.test_kanban_run_delivery import FEATURE, adapters, delivered, installed, world
from tests.hermes_cli.test_kanban_run_delivery import conn, kanban_home
from tests.hermes_cli.test_kanban_run_worker import _git, add_worktree

pytestmark = pytest.mark.usefixtures("epic_beads_healthy")


class EpicReader:
    """Stands in for ``bd show`` / ``bd list --parent``: reads only, and records each read."""

    def __init__(self, status="open", children=("ep-1.1", "ep-1.2"), open_children=()):
        self.status, self.children, self.open = status, children, list(open_children)
        self.calls = []

    def __call__(self, beads_repo, epic_id):
        self.calls.append((beads_repo, epic_id))
        return {"id": epic_id, "status": self.status, "children": len(self.children),
                "open_children": sorted(self.open)}


@pytest.fixture
def epic(adapters):
    reader = EpicReader()
    gw_closeout.install(epic_reader=reader)
    yield reader
    DEFAULT_REGISTRY.unregister(closeout.CLOSEOUT_KIND)
    DEFAULT_OBSERVERS.unregister(closeout.CLOSEOUT_KIND)


def _branches(repo, prefix="wt/"):
    return _git(repo, "for-each-ref", "--format=%(refname:short)", f"refs/heads/{prefix}").split()


def _status(repo):
    return _git(repo, "status", "--porcelain", "--untracked-files=all").strip()


def _clean_start(world):
    """The tree the owner had when the run started: clean, with a tracked Beads audit log."""
    with (world.repo / ".git" / "info" / "exclude").open("a") as fh:
        fh.write("/openspec/changes/demo/\n")  # the test's own change folder, made before the run
        # The test worlds put checkouts inside the repository; a real run keeps them under the run
        # artifacts root. Their removal is checked directly (no branch, no folder).
        fh.write("/.worktrees/\n")
    (world.repo / ".beads").mkdir(exist_ok=True)
    (world.repo / ".beads" / "interactions.jsonl").write_text(
        json.dumps({"id": "int-old", "actor": "ryder", "issue_id": "ep-1"}) + "\n")
    _git(world.repo, "add", ".beads/interactions.jsonl")
    _git(world.repo, "commit", "-q", "-m", "bd: record interactions")
    assert _status(world.repo) == ""


def _record(world, task_id, attempt, checkout, branch):
    from hermes_cli.kanban_run_cards import card_attempt
    number = card_attempt(world.conn, task_id, attempt) or 1
    rco._record_checkout(world.conn, task_id, attempt, number, checkout, branch, world.base, [])


def _beads_writes(world, issues=("ep-1.1",)):
    """What the run's ``bd update --claim`` and ``bd close`` append to the tracked audit log."""
    actor = f"hermes-epic-run/{world.run_id}"
    with (world.repo / ".beads" / "interactions.jsonl").open("a") as fh:
        for n, issue in enumerate(issues):
            fh.write(json.dumps({"id": f"int-{n}", "kind": "field_change", "actor": actor, "issue_id": issue,
                                 "extra": {"field": "status", "new_value": "closed"}}) + "\n")


def _messages(world, key):
    return [m for m in world.conn.execute("SELECT * FROM epic_run_messages WHERE run_id = ? ORDER BY id",
                                          (world.run_id,)) if m["message_id"] == f"{world.run_id}:{key}"]


# --------------------------------------------------------------------------
# Acceptance: a delivered run leaves no wt/ branches and a clean working tree
# --------------------------------------------------------------------------

def test_a_delivered_run_leaves_no_wt_branches_and_a_clean_working_tree(world, epic, delivered):
    _clean_start(world)
    world.set_terms()
    # A failed first attempt: its checkout (with the worker's unfinished edit) and branch.
    failed = add_worktree(world.repo, f"{world.task_id}-r1", world.base)
    (failed / "half-done.txt").write_text("unfinished\n")
    _record(world, world.task_id, 1, failed, f"wt/{world.task_id}-r1")
    # The attempt that succeeds works in the world's checkout.
    _record(world, world.task_id, 2, world.checkout, "wt/t1")
    _beads_writes(world)
    assert len(_branches(world.repo)) == 2 and _status(world.repo) != ""

    DEFAULT_REGISTRY.unregister(closeout.CLOSEOUT_KIND)  # hold delivery at the closeout to look
    world.hand_off(FEATURE, rounds=5)
    assert world.run()["status"] == "active" and delivered == []
    (pending,) = world.actions(closeout.CLOSEOUT_KIND)
    assert pending["status"] == "reserved" and pending["action_key"] == f"closeout:{world.head()}:1"
    # Kept while the run lives (1.6): the failed attempt's checkout and its edit are still there.
    assert (failed / "half-done.txt").is_file() and f"wt/{world.task_id}-r1" in _branches(world.repo)

    gw_closeout.install(epic_reader=epic)
    world.drive(2)
    run = world.run()
    assert run["status"] == rd.DELIVERED
    assert _branches(world.repo) == []
    assert _status(world.repo) == ""
    assert not failed.exists() and not world.checkout.exists()
    # The run's Beads lines are kept with the run, not in the owner's tree.
    archive = closeout._archive_path(world.conn, world.run_id)
    archived = [json.loads(line) for line in open(archive)]
    assert [a["actor"] for a in archived] == [f"hermes-epic-run/{world.run_id}"]
    ((_, payload),) = delivered
    assert payload["closeout"]["clean"] is True and payload["closeout"]["left"] == []
    assert payload["closeout"]["beads_lines_archived"] == 1


def test_the_receipt_reports_the_cleanup(world, epic):
    _clean_start(world)
    world.set_terms()
    _record(world, world.task_id, 1, world.checkout, "wt/t1")
    world.hand_off(FEATURE, rounds=6)
    assert world.run()["status"] == rd.DELIVERED
    (receipt,) = _messages(world, "receipt")
    assert "Cleanup: no attempt checkout or wt/ branch of this run is left; the working tree is clean." \
        in receipt["body"]


def test_changes_the_run_did_not_make_are_left_and_named(world, epic, delivered):
    _clean_start(world)
    world.set_terms()
    _record(world, world.task_id, 1, world.checkout, "wt/t1")
    (world.repo / "owner-notes.txt").write_text("mine\n")
    with (world.repo / ".beads" / "interactions.jsonl").open("a") as fh:
        fh.write(json.dumps({"id": "int-owner", "actor": "ryder", "issue_id": "ep-9"}) + "\n")
    _beads_writes(world)
    world.hand_off(FEATURE, rounds=6)

    assert world.run()["status"] == rd.DELIVERED and _branches(world.repo) == []
    assert (world.repo / "owner-notes.txt").read_text() == "mine\n"
    audit = (world.repo / ".beads" / "interactions.jsonl").read_text()
    assert "int-owner" in audit and f"hermes-epic-run/{world.run_id}" not in audit
    ((_, payload),) = delivered
    assert sorted(payload["closeout"]["dirty"]) == [".beads/interactions.jsonl", "owner-notes.txt"]
    (receipt,) = _messages(world, "receipt")
    assert "still has changes the run did not make" in receipt["body"] and "owner-notes.txt" in receipt["body"]


# --------------------------------------------------------------------------
# Acceptance: it asks once about closing the epic, and never closes it
# --------------------------------------------------------------------------

def test_it_asks_once_about_closing_the_epic_and_never_closes_it(world, epic):
    _clean_start(world)
    world.set_terms()
    world.hand_off(FEATURE, rounds=6)
    assert world.run()["status"] == rd.DELIVERED
    (question,) = _messages(world, closeout.EPIC_MESSAGE_KEY)
    assert "Every child of epic ep-1 is closed" in question["body"] and "bd close ep-1" in question["body"]
    world.drive(3)
    assert len(_messages(world, closeout.EPIC_MESSAGE_KEY)) == 1
    assert [e for e in runs.list_events(world.conn, world.run_id) if e["kind"] == "epic_close_asked"] != []
    assert len([e for e in runs.list_events(world.conn, world.run_id) if e["kind"] == "epic_close_asked"]) == 1
    # Never closed: no close action names the epic, and Beads was only read.
    assert all(runs.action_inputs(a).get("issue_id") != "ep-1" for a in world.actions("close"))
    assert epic.calls == [(str(world.repo), "ep-1")]


@pytest.mark.parametrize("reader", [
    EpicReader(open_children=("ep-1.2",)),  # a child (say a follow-up filed under it) is still open
    EpicReader(status="closed"),            # already closed
    EpicReader(children=()),                # no children read
])
def test_no_epic_question_unless_every_child_is_closed_and_the_epic_open(world, adapters, reader):
    gw_closeout.install(epic_reader=reader)
    try:
        world.set_terms()
        world.hand_off(FEATURE, rounds=6)
        assert world.run()["status"] == rd.DELIVERED
        assert _messages(world, closeout.EPIC_MESSAGE_KEY) == []
    finally:
        DEFAULT_REGISTRY.unregister(closeout.CLOSEOUT_KIND)
        DEFAULT_OBSERVERS.unregister(closeout.CLOSEOUT_KIND)


# --------------------------------------------------------------------------
# The closeout itself
# --------------------------------------------------------------------------

def test_a_failed_removal_retries_and_then_asks(world, epic, monkeypatch):
    world.set_terms()
    _record(world, world.task_id, 1, world.checkout, "wt/t1")
    real = closeout._git

    def refusing(repo, *args):
        if args[:2] == ("worktree", "remove"):
            return type("P", (), {"returncode": 1, "stdout": "", "stderr": "locked"})()
        return real(repo, *args)

    monkeypatch.setattr(closeout, "_git", refusing)
    monkeypatch.setattr(rd, "RETRY_SECONDS", 0)
    world.hand_off(FEATURE, rounds=8)
    assert world.run()["status"] == "active"
    rounds = world.actions(closeout.CLOSEOUT_KIND)
    assert len(rounds) == rd.MAX_ROUNDS and all(r["outcome"] == "failed" for r in rounds)
    (question,) = world.question(f"delivery_blocked:closeout:{world.head()}")
    assert "The cleanup after delivery" in question["body"] and "locked" in question["body"]
    assert "wt/t1" in _branches(world.repo)  # nothing half-removed: the branch goes with its checkout


def test_an_interrupted_closeout_is_run_again():
    outcome, _result, reason = closeout.observe_closeout({"repo": "/nonexistent", "checkouts": []})
    assert outcome == "failed" and "runs it again" in reason


def test_tidy_moves_only_the_runs_own_new_lines(tmp_path):
    repo = tmp_path / "repo"
    _git(tmp_path, "init", "-q", "-b", "main", str(repo))
    _git(repo, "config", "user.name", "T")
    _git(repo, "config", "user.email", "t@example.invalid")
    audit = repo / ".beads" / "interactions.jsonl"
    audit.parent.mkdir()
    old_run = json.dumps({"id": "a", "actor": "hermes-epic-run/er_1"})
    audit.write_text(old_run + "\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    other = json.dumps({"id": "b", "actor": "hermes-epic-run/er_2"})
    ours = json.dumps({"id": "c", "actor": "hermes-epic-run/er_1"})
    audit.write_text("\n".join([old_run, other, ours, "not json"]) + "\n")
    archive = tmp_path / "run" / closeout.ARCHIVE_NAME

    assert closeout.tidy_interactions(repo, "hermes-epic-run/er_1", archive) == 1
    assert audit.read_text().splitlines() == [old_run, other, "not json"]  # committed and others' lines stay
    assert archive.read_text().splitlines() == [ours]
    assert closeout.tidy_interactions(repo, "hermes-epic-run/er_1", archive) == 0  # idempotent
    assert archive.read_text().splitlines() == [ours]


def test_only_recorded_attempt_branches_are_removed(world):
    keep = add_worktree(world.repo, "not-ours", world.base)
    inputs = {"repo": str(world.repo), "checkouts": [
        {"checkout": str(world.checkout), "branch": "wt/t1"},
        {"checkout": str(world.repo), "branch": "main"},  # never a non-attempt branch
    ]}
    outcome, result, reason = closeout.run_closeout(inputs, epic_reader=lambda *_: None)
    assert outcome == "failed" and "main is not an attempt branch" in reason
    assert result["removed_branches"] == ["wt/t1"] and not world.checkout.exists()
    assert keep.exists() and "wt/not-ours" in _branches(world.repo) and "main" in _branches(world.repo, "main")
