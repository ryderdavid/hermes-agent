"""Provisional run handoffs in review, saved before worker exit (hermes-agent-dkt.17, task 3.2).

Spec: beads-epic-runner design Decision 6; requirements "Handoffs are provisional and
runner-controlled", "Done means integrated" and "The runner makes every candidate commit".
"""

from __future__ import annotations

import json
import subprocess
import time
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_db_notify as kbn
from hermes_cli import kanban_epic_runs as runs
from hermes_cli import kanban_run_handoff as handoff
from hermes_cli import kanban_run_worker as rw
from hermes_cli.kanban_run_cards import create_run_card
from tests.hermes_cli.test_kanban_run_worker import _freeze, _restore_writable, add_worktree, make_repo

# The notifier's event kinds (gateway/kanban_watchers_notifier.py TERMINAL_KINDS).
NOTIFY_KINDS = ("completed", "blocked", "gave_up", "crashed", "timed_out", "status", "archived", "unblocked",
                "block_loop_detected", "review_requested", "changes_requested")


@pytest.fixture(autouse=True)
def _beads_healthy(monkeypatch):
    """These tests are not about Beads health: treat every run's Beads as healthy.
    (The real hook refuses a run card until its run has a healthy Beads check.)"""
    from hermes_cli import kanban_run_admission as _adm
    monkeypatch.setattr(_adm, "_DEFAULT_CHECKS_INSTALLED", True)
    monkeypatch.setitem(_adm._CHECKS, "beads_health", (_adm.BEADS_UNAVAILABLE, lambda conn, member: None))


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for var in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID", "HERMES_KANBAN_CLAIM_LOCK", "HERMES_KANBAN_DB",
                "HERMES_EPIC_RUN_WORKER", "HERMES_EPIC_RUN_BOUNDARY", "HERMES_EPIC_RUN_ATTEMPT_DIR"):
        monkeypatch.delenv(var, raising=False)
    kb.init_db()
    return home


@pytest.fixture
def conn(kanban_home):
    c = kbc.connect()
    try:
        yield c
    finally:
        c.close()


@pytest.fixture(autouse=True)
def installed():
    saved_phases, saved_rules = dict(runs._PHASES), dict(runs._ACTION_RULES)
    handoff.install()
    try:
        yield
    finally:
        runs._PHASES.clear()
        runs._PHASES.update(saved_phases)
        runs._ACTION_RULES.clear()
        runs._ACTION_RULES.update(saved_rules)


class World:
    def __init__(self, conn, home, tmp_path, monkeypatch):
        self.conn, self.home, self.monkeypatch = conn, home, monkeypatch
        self.repo, base = make_repo(tmp_path)
        self.run_id, self.shot = _freeze(conn, home, self.repo, base)
        self.checkout = add_worktree(self.repo, "t1", base)
        with kb.write_txn(conn):
            conn.execute("INSERT INTO epic_run_requirements (run_id, issue_id, created_at, updated_at) "
                         "VALUES (?, 'ep-1.1', 0, 0)", (self.run_id,))
        self.task_id = create_run_card(conn, run_id=self.run_id, issue_id="ep-1.1", title="ep-1.1",
                                       assignee="worker", workspace_kind="worktree",
                                       workspace_path=str(self.checkout))
        self.executors = []

    # -- worker side ------------------------------------------------------------------
    def start_attempt(self):
        task = kb.claim_task(self.conn, self.task_id)
        assert task is not None
        boundary = rw.prepare_boundary(self.conn, board_root=self.home, task_id=self.task_id,
                                       attempt=task.current_run_id, checkout=self.checkout, image="img")
        for key, value in rw.worker_env(boundary).items():
            self.monkeypatch.setenv(key, value)
        self.monkeypatch.setenv("HERMES_KANBAN_TASK", self.task_id)
        self.monkeypatch.setenv("HERMES_KANBAN_DB", str(kb.kanban_db_path()))
        self.monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(task.current_run_id))
        self.monkeypatch.setenv("HERMES_KANBAN_CLAIM_LOCK", task.claim_lock)
        return task

    def request(self, **args):
        from tools import epic_run_handoff_tool as tool
        args.setdefault("summary", "did the work")
        return json.loads(tool._handle(args))

    # -- runner side ------------------------------------------------------------------
    def executor(self):
        from gateway.epic_run_executor import EpicRunExecutor
        ex = EpicRunExecutor(lambda: [kb.DEFAULT_BOARD])
        self.executors.append(ex)
        return ex

    def drive(self, rounds=3):
        """Run step, executor, run step: the gateway's tick-then-poll loop."""
        ex = self.executor()
        for _ in range(rounds):
            runs.run_step(self.conn)
            ex.poll_once()
            assert ex.wait_idle(30)
        runs.run_step(self.conn)

    def task(self):
        return kb.get_task(self.conn, self.task_id)

    def commits(self):
        return int(subprocess.run(["git", "-C", str(self.checkout), "rev-list", "--count", "HEAD"],
                                  capture_output=True, text=True, check=True).stdout.strip())

    def head(self):
        return subprocess.run(["git", "-C", str(self.checkout), "rev-parse", "HEAD"],
                              capture_output=True, text=True, check=True).stdout.strip()

    def events(self, kind, task_id=None):
        return [json.loads(r[0]) if r[0] else None for r in self.conn.execute(
            "SELECT payload FROM task_events WHERE task_id = ? AND kind = ? ORDER BY id",
            (task_id or self.task_id, kind))]

    def stamp(self, filename="feature.txt"):
        self.start_attempt()
        (self.checkout / filename).write_text(f"{filename}\n")
        saved = self.request(evidence=[{"criterion": "it works", "evidence": "ran it"}])
        assert saved["ok"], saved
        self.drive()
        row = handoff.get_handoff(self.conn, saved["handoff_id"])
        assert row["status"] == handoff.STAMPED and self.task().status == "review"
        return saved["handoff_id"]

    def close(self):
        for ex in self.executors:
            ex.shutdown(wait=True)
        _restore_writable(self.shot.path)


@pytest.fixture
def world(conn, kanban_home, tmp_path, monkeypatch):
    w = World(conn, kanban_home, tmp_path, monkeypatch)
    try:
        yield w
    finally:
        w.close()


# --------------------------------------------------------------------------
# The request, saved against the attempt before the worker exits
# --------------------------------------------------------------------------

def test_request_is_saved_on_the_board_bound_to_the_attempt(world):
    task = world.start_attempt()
    (world.checkout / "new.txt").write_text("x\n")
    saved = world.request(summary="added new.txt", evidence=[{"criterion": "c1", "evidence": "e1"}],
                          discoveries=["flaky test in foo", {"text": "docs are stale"}])
    assert saved["ok"] and saved["handoff_id"].startswith("rh_")
    row = handoff.get_handoff(world.conn, saved["handoff_id"])
    assert (row["status"], row["task_id"], row["run_id"]) == ("requested", world.task_id, world.run_id)
    assert (row["attempt_run_id"], row["claim_lock"]) == (task.current_run_id, task.claim_lock)
    assert json.loads(row["evidence"]) == [{"criterion": "c1", "evidence": "e1"}]
    assert json.loads(row["discoveries"]) == [
        {"item_id": f"{saved['handoff_id']}.d1", "text": "flaky test in foo"},
        {"item_id": f"{saved['handoff_id']}.d2", "text": "docs are stale"}]
    assert "new.txt" in json.loads(row["changed_paths"])
    assert json.loads(row["boundary"])["git_dir"].endswith("worktrees/t1")
    assert row["candidate_commit"] is None and world.commits() == 1  # workers never commit
    # One request per attempt: a second call names the first.
    again = world.request(summary="other")
    assert again["handoff_id"] == saved["handoff_id"] and again["already_requested"]
    # The worker's goal loop is over.
    assert kb.goal_run_status(world.conn, world.task_id, task.current_run_id) == "handoff_requested"


def test_request_is_refused_without_a_bound_attempt(world):
    world.start_attempt()
    world.monkeypatch.delenv("HERMES_KANBAN_CLAIM_LOCK")
    out = world.request()
    assert "error" in out and "attempt" in out["error"]
    assert handoff.list_handoffs(world.conn, task_id=world.task_id) == []


def test_request_from_a_superseded_attempt_is_refused(world):
    world.start_attempt()
    with kb.write_txn(world.conn):
        world.conn.execute("UPDATE tasks SET claim_lock = 'someone-else' WHERE id = ?", (world.task_id,))
    out = world.request()
    assert "no longer holds" in out["error"]


# --------------------------------------------------------------------------
# Acceptance: a dead-worker sweep after the request but before the commit queues no retry
# --------------------------------------------------------------------------

def test_sweeps_after_the_request_but_before_the_commit_queue_no_retry(world, monkeypatch):
    task = world.start_attempt()
    (world.checkout / "feature.txt").write_text("x\n")
    saved = world.request()
    # The worker exited: a dead pid under this host's claim, long past every limit.
    dead = subprocess.Popen(["true"])
    dead.wait()
    old = int(time.time()) - 10_000
    with kb.write_txn(world.conn):
        world.conn.execute(
            "UPDATE tasks SET worker_pid = ?, worker_started_at = NULL, started_at = ?, claim_expires = ?, "
            "max_runtime_seconds = 1, last_heartbeat_at = NULL WHERE id = ?", (dead.pid, old, old, world.task_id))
        world.conn.execute("UPDATE task_runs SET started_at = ? WHERE id = ?", (old, task.current_run_id))
    monkeypatch.setattr(kb, "_resolve_crash_grace_seconds", lambda: 0)

    assert kbd.detect_crashed_workers(world.conn) == []
    assert kb.release_stale_claims(world.conn) == 0
    assert kbd.detect_stale_running(world.conn, stale_timeout_seconds=1) == []
    assert kbd.enforce_max_runtime(world.conn) == []
    with kb.write_txn(world.conn):  # broken claim bookkeeping is no reason to re-queue it either
        world.conn.execute("UPDATE tasks SET claim_expires = NULL WHERE id = ?", (world.task_id,))
    assert kbd.reconcile_orphaned_running(world.conn) == []
    with kb.write_txn(world.conn):
        world.conn.execute("UPDATE tasks SET claim_expires = ? WHERE id = ?", (old, world.task_id))

    after = world.task()
    assert (after.status, after.current_run_id, after.claim_lock) == ("running", task.current_run_id,
                                                                     task.claim_lock)
    assert after.consecutive_failures == 0
    for kind in ("crashed", "reclaimed", "stale", "timed_out", "reconciled", "gave_up", "protocol_violation"):
        assert world.events(kind) == [], kind

    # The runner's commit and stamp proceed.
    world.drive()
    row = handoff.get_handoff(world.conn, saved["handoff_id"])
    assert row["status"] == "stamped" and row["candidate_commit"] == world.head()
    assert world.task().status == "review" and world.commits() == 2


def test_a_cancellation_outranks_a_saved_request(world):
    world.start_attempt()
    saved = world.request()
    assert kb.reclaim_task(world.conn, world.task_id, reason="operator stop")
    assert world.task().status == "blocked"
    world.drive()
    assert handoff.get_handoff(world.conn, saved["handoff_id"])["status"] == "superseded"
    assert world.commits() == 1  # nothing committed for a cancelled attempt


def test_the_runner_waits_for_the_worker_to_exit(world):
    world.start_attempt()
    world.request()
    with kb.write_txn(world.conn):  # this test process stands in for a live worker
        world.conn.execute("UPDATE tasks SET worker_pid = ? WHERE id = ?", (__import__("os").getpid(), world.task_id))
    runs.run_step(world.conn)
    assert [a for a in runs.list_actions(world.conn, world.run_id) if a["kind"] == "commit"] == []


# --------------------------------------------------------------------------
# Acceptance: a restart after the commit but before the stamp stamps the existing SHA once
# --------------------------------------------------------------------------

def test_restart_after_the_recorded_commit_stamps_it_once(world):
    world.start_attempt()
    (world.checkout / "feature.txt").write_text("x\n")
    saved = world.request()
    runs.run_step(world.conn)  # reserves the commit
    ex = world.executor()
    ex.poll_once()
    assert ex.wait_idle(30)  # committed and recorded; the process dies before the next run step
    assert world.commits() == 2
    with kbc.connect_closing() as fresh:  # the restarted gateway
        runs.run_step(fresh, startup=True)
        runs.run_step(fresh)
    row = handoff.get_handoff(world.conn, saved["handoff_id"])
    assert row["status"] == "stamped" and row["candidate_commit"] == world.head()
    assert world.commits() == 2 and len(world.events(handoff.STAMP_EVENT)) == 1
    world.drive()
    assert world.commits() == 2 and len(world.events(handoff.STAMP_EVENT)) == 1


def test_restart_after_an_unrecorded_commit_settles_by_observation_and_stamps_once(world):
    world.start_attempt()
    (world.checkout / "feature.txt").write_text("x\n")
    saved = world.request()
    runs.run_step(world.conn)
    # A previous gateway claimed the commit, made it, and died before recording the result.
    [action] = runs.claim_actions(world.conn, executor_id="exec-dead", kinds=["commit"])
    outcome, result, _ = handoff.commit_handoff(runs.action_inputs(action))
    assert outcome == "succeeded" and world.commits() == 2
    sha = result["sha"]
    with kbc.connect_closing() as fresh:
        runs.run_step(fresh, startup=True)  # held unknown, then an observation is reserved
    assert runs.list_actions(world.conn, world.run_id)[0]["status"] == "unknown"
    world.drive()
    row = handoff.get_handoff(world.conn, saved["handoff_id"])
    assert row["status"] == "stamped" and row["candidate_commit"] == sha == world.head()
    assert world.commits() == 2 and len(world.events(handoff.STAMP_EVENT)) == 1


def test_an_interrupted_commit_that_never_happened_is_committed_again(world):
    world.start_attempt()
    (world.checkout / "feature.txt").write_text("x\n")
    saved = world.request()
    runs.run_step(world.conn)
    runs.claim_actions(world.conn, executor_id="exec-dead", kinds=["commit"])  # died before committing
    with kbc.connect_closing() as fresh:
        runs.run_step(fresh, startup=True)
    world.drive(rounds=4)
    row = handoff.get_handoff(world.conn, saved["handoff_id"])
    assert row["status"] == "stamped" and row["candidate_commit"] == world.head() and world.commits() == 2


def test_the_stamp_names_the_runner_commit_and_keeps_the_count(world):
    with kb.write_txn(world.conn):
        world.conn.execute("UPDATE tasks SET consecutive_failures = 1 WHERE id = ?", (world.task_id,))
    handoff_id = world.stamp()
    row = handoff.get_handoff(world.conn, handoff_id)
    assert json.loads(row["changed_paths"]) == ["feature.txt"]
    [stamp] = world.events(handoff.STAMP_EVENT)
    assert stamp["handoff_id"] == handoff_id and stamp["candidate_commit"] == world.head()
    assert stamp["evidence"] == [{"criterion": "it works", "evidence": "ran it"}]
    task = world.task()
    assert task.consecutive_failures == 1 and task.workspace_path == str(world.checkout)
    assert task.claim_lock is None and task.current_run_id is None
    run = world.conn.execute("SELECT outcome, status FROM task_runs WHERE task_id = ? ORDER BY id DESC LIMIT 1",
                             (world.task_id,)).fetchone()
    assert (run["outcome"], run["status"]) == ("run_handoff", "review")
    assert "Hermes-Run-Handoff: " + handoff_id in subprocess.run(
        ["git", "-C", str(world.checkout), "log", "-1", "--format=%B"], capture_output=True, text=True, check=True).stdout


def test_a_nested_repository_is_a_rejected_handoff(world):
    world.start_attempt()
    nested = world.checkout / "vendor" / "lib"
    nested.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(nested)], check=True)
    subprocess.run(["git", "-C", str(nested), "-c", "user.name=t", "-c", "user.email=t@x", "commit", "-q",
                    "--allow-empty", "-m", "inner"], check=True)
    saved = world.request()
    world.drive()
    row = handoff.get_handoff(world.conn, saved["handoff_id"])
    assert row["status"] == "rejected" and "nested Git repository" in row["reason"]
    task = world.task()
    assert task.status == "ready" and task.consecutive_failures == 1 and "nested" in task.last_failure_error
    assert world.commits() == 1


# --------------------------------------------------------------------------
# Acceptance: review dispatch on, the stamped run card gets no reviewer and no notification
# --------------------------------------------------------------------------

def test_stamped_run_card_gets_no_reviewer_or_notification_while_a_control_card_does(world, monkeypatch):
    import hermes_cli.config as cfgmod
    import hermes_cli.profiles as profmod
    conn = world.conn
    monkeypatch.setattr(profmod, "profile_exists", lambda name: True)
    monkeypatch.setattr(cfgmod, "load_config", lambda *a, **k: {"kanban": {"review_dispatch": True}})
    assert kbd.review_dispatch_enabled()
    control = kb.create_task(conn, title="control", assignee="worker")
    for tid in (world.task_id, control):
        kbn.add_notify_sub(conn, task_id=tid, platform="slack", chat_id="C1", thread_id="T1")
    claimed = kb.claim_task(conn, control)
    assert kb.request_review(conn, control, summary="please review", expected_run_id=claimed.current_run_id)
    world.stamp()

    res = kbd.dispatch_once(conn, dry_run=True)
    spawned = [s[0] for s in res.spawned]
    assert control in spawned and world.task_id not in spawned

    def notified(tid):
        _old, _new, events = kbn.claim_unseen_events_for_sub(
            conn, task_id=tid, platform="slack", chat_id="C1", thread_id="T1", kinds=NOTIFY_KINDS)
        return [e.kind for e in events]
    assert notified(control) == ["review_requested"]
    assert notified(world.task_id) == []

    # Direct claims, approval and reopen are the runner's alone.
    assert kb.claim_review_task(conn, world.task_id) is None
    assert kb.complete_task(conn, world.task_id, result="approve") is False
    assert kb.reopen_review_task(conn, world.task_id) is False
    assert world.task().status == "review"


def test_notifier_kinds_match_the_gateway():
    try:
        from gateway.kanban_watchers_notifier import TERMINAL_KINDS
    except Exception as exc:  # pragma: no cover - gateway import guard
        pytest.skip(f"gateway notifier not importable here: {exc}")
    assert set(TERMINAL_KINDS) == set(NOTIFY_KINDS)
    assert handoff.STAMP_EVENT not in TERMINAL_KINDS and "run_handoff_requested" not in TERMINAL_KINDS


def test_a_stamped_run_card_reserves_no_review_slot(world, monkeypatch):
    import hermes_cli.config as cfgmod
    import hermes_cli.profiles as profmod
    monkeypatch.setattr(profmod, "profile_exists", lambda name: True)
    monkeypatch.setattr(cfgmod, "load_config", lambda *a, **k: {"kanban": {"review_dispatch": True}})
    world.stamp()
    ready = kb.create_task(world.conn, title="ready work", assignee="worker")
    assert not kbd.has_spawnable_review(world.conn)
    res = kbd.dispatch_once(world.conn, dry_run=True, max_spawn=1)
    assert [s[0] for s in res.spawned] == [ready]


# --------------------------------------------------------------------------
# Acceptance: two rejected handoffs count two charges
# --------------------------------------------------------------------------

def test_two_rejected_handoffs_count_two_charges_and_park_the_card(world):
    first = world.stamp("one.txt")
    assert handoff.reject_handoff(world.conn, first, "check c1 failed")
    task = world.task()
    assert task.status == "ready" and task.consecutive_failures == 1
    assert "check c1 failed" in task.last_failure_error
    # One charge per handoff ID: rejecting it again changes nothing.
    assert handoff.reject_handoff(world.conn, first, "again") is False
    assert world.task().consecutive_failures == 1

    second = world.stamp("two.txt")
    assert second != first
    assert handoff.reject_handoff(world.conn, second, "check c1 still failing")
    task = world.task()
    assert task.consecutive_failures == 2
    rejected = world.events(handoff.REJECT_EVENT)
    assert [r["handoff_id"] for r in rejected] == [first, second] and all(r["charged"] for r in rejected)
    # The budget sees both attempts, neither with progress; the card parks.
    from hermes_cli.kanban_budget import attempts_without_progress
    assert attempts_without_progress(handoff.budget_history(world.conn, world.task_id)) == 2
    assert task.status == "blocked" and world.events("gave_up")[-1]["handoff_id"] == second
    kb.recompute_ready(world.conn)
    assert world.task().status == "blocked"


# --------------------------------------------------------------------------
# Acceptance: an accepted but unintegrated card keeps its dependants waiting
# --------------------------------------------------------------------------

def test_accepted_but_unintegrated_card_keeps_its_dependants_waiting(world):
    dependant = kb.create_task(world.conn, title="dependant", assignee="worker", parents=[world.task_id])
    handoff_id = world.stamp()
    assert handoff.accept_handoff(world.conn, handoff_id, verdict={"checks": {"it works": True}})
    kb.recompute_ready(world.conn)
    assert world.task().status == "review"
    assert kb.get_task(world.conn, dependant).status == "todo"
    assert kb.claim_task(world.conn, dependant) is None
    assert kb.complete_task(world.conn, world.task_id, result="approve") is False
    # Bead 4.2's hook: integrated, so done; the dependant is released.
    assert handoff.mark_integrated(world.conn, handoff_id, integrated_sha="abc123")
    assert world.task().status == "done"
    assert kb.get_task(world.conn, dependant).status == "ready"
    req = world.conn.execute("SELECT status, integrated_sha FROM epic_run_requirements WHERE task_id = ?",
                             (world.task_id,)).fetchone()
    assert (req["status"], req["integrated_sha"]) == ("integrated", "abc123")
    assert handoff.get_handoff(world.conn, handoff_id)["status"] == "integrated"
    assert handoff.mark_integrated(world.conn, handoff_id, integrated_sha="abc123") is False


def test_ordinary_review_cards_keep_their_review_paths(conn):
    tid = kb.create_task(conn, title="ordinary", assignee="worker")
    claimed = kb.claim_task(conn, tid)
    assert kb.request_review(conn, tid, summary="s", expected_run_id=claimed.current_run_id)
    assert kb.reopen_review_task(conn, tid)
    claimed = kb.claim_task(conn, tid)
    assert kb.request_review(conn, tid, summary="s", expected_run_id=claimed.current_run_id)
    assert kb.claim_review_task(conn, tid) is not None


# --------------------------------------------------------------------------
# The goal loop ends when the request is saved
# --------------------------------------------------------------------------

def test_goal_loop_stops_once_the_handoff_is_requested():
    from hermes_cli import goals
    turns = []
    result = goals.run_kanban_goal_loop(
        task_id="t_run", goal_text="do it", run_turn=lambda p: turns.append(p) or "x",
        task_status_fn=lambda: "handoff_requested", block_fn=lambda m: None, max_turns=5,
        first_response="x", run_card=True)
    assert result["outcome"] == "run_handoff_requested_by_worker" and turns == []
