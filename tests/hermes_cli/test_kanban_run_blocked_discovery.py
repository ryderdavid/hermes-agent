"""A worker can end an attempt blocked on a discovery (hermes-agent-dkt.44).

Spec: beads-epic-runner design Decision 6 ("A worker can instead end with blocked on a discovery")
and Decision 12 (discovered work).

Acceptance: a worker blocked on a discovery under an existing criterion waits for the filed child
and resumes; one blocked on a new obligation raises one question and is not charged.

Driven through the real ``epic_run_handoff`` tool, the run step and the executor. The Beads board
is a disposable one under pytest's tmp dir (the claims tests' sandbox); no real board is touched.
"""

from __future__ import annotations

import json
import subprocess

import pytest

from gateway import epic_run_discoveries as gw_disc
from gateway.epic_run_executor import ActionKindRegistry, EpicRunExecutor, ObserverRegistry, ObserveTargets
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_epic_run_chat as chat
from hermes_cli import kanban_epic_runs as runs
from hermes_cli import kanban_run_blocked as blocked
from hermes_cli import kanban_run_discoveries as disc
from hermes_cli import kanban_run_handoff as handoff
from hermes_cli import kanban_run_incomplete as incomplete
from hermes_cli import kanban_run_worker as rw
from hermes_cli.kanban_run_cards import create_run_card
from tests.hermes_cli.test_epic_run_beads_claims import BD, Sandbox
from tests.hermes_cli.test_kanban_run_worker import _freeze, _restore_writable, add_worktree, make_repo

pytestmark = [pytest.mark.skipif(BD is None, reason="bd is not installed"),
              pytest.mark.usefixtures("epic_beads_healthy")]
ACTOR = "epic-runner-actor"


@pytest.fixture(scope="module")
def sandbox(tmp_path_factory):
    return Sandbox(tmp_path_factory.mktemp("beads-blocked"))


@pytest.fixture
def conn(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    for var in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID", "HERMES_KANBAN_CLAIM_LOCK", "HERMES_KANBAN_DB",
                "HERMES_KANBAN_BOARD", "HERMES_EPIC_RUN_WORKER", "HERMES_EPIC_RUN_BOUNDARY",
                "HERMES_EPIC_RUN_ATTEMPT_DIR"):
        monkeypatch.delenv(var, raising=False)
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    # The run's own Beads health check is bead 2.3's concern: count it healthy for filing and reads.
    monkeypatch.setattr(disc, "_beads_ready", lambda conn, run_id: True)
    saved_phases, saved_statuses, saved_rules = dict(runs._PHASES), dict(runs._PHASE_STATUSES), dict(runs._ACTION_RULES)
    runs._PHASES.clear()
    c = kbc.connect()
    try:
        yield c
    finally:
        c.close()
        runs._PHASES.clear()
        runs._PHASES.update(saved_phases)
        runs._PHASE_STATUSES.clear()
        runs._PHASE_STATUSES.update(saved_statuses)
        runs._ACTION_RULES.clear()
        runs._ACTION_RULES.update(saved_rules)


class World:
    """An epic with two required issues (each with one confirmed criterion), a run card for the
    second with its own checkout, and the gateway's executor wired to a real bd board."""

    def __init__(self, conn, sandbox, tmp_path, monkeypatch):
        self.conn, self.sandbox, self.monkeypatch = conn, sandbox, monkeypatch
        self.home = kb.kanban_db_path().parent
        self.epic = self._bd_create("Epic", "--type", "epic")
        self.a = self._bd_create("Login", "--parent", self.epic)
        self.b = self._bd_create("Logout", "--parent", self.epic)
        self.repo, base = make_repo(tmp_path)
        terms = {"beads": {"actor": ACTOR, "repo_path": str(sandbox.repo)}, "required": [
            {"issue_id": self.a, "title": "Login", "criteria": [
                {"id": f"{self.a}#c1", "text": "Login works with a password", "probe": None}]},
            {"issue_id": self.b, "title": "Logout", "criteria": [
                {"id": f"{self.b}#c1", "text": "Logout clears the session", "probe": None}]}]}
        run_id = runs.create_run(conn, epic_id=self.epic, base_sha=base, repo=str(self.repo), terms=terms)
        self.run_id, self.shot = _freeze(conn, self.home, self.repo, base, run_id=run_id)
        with kb.write_txn(conn):
            for issue in (self.a, self.b):
                conn.execute("INSERT INTO epic_run_requirements (run_id, issue_id, title, created_at, updated_at) "
                             "VALUES (?, ?, ?, 1, 1)", (self.run_id, issue, issue))
        self.checkout = add_worktree(self.repo, "b1", base)
        self.task_id = create_run_card(conn, run_id=self.run_id, issue_id=self.b, title=self.b, assignee="worker",
                                       workspace_kind="worktree", workspace_path=str(self.checkout))
        # What the dispatcher and the gateway install.
        handoff.install()
        self.registry, observers, targets = ActionKindRegistry(), ObserverRegistry(), ObserveTargets()
        gw_disc.install(registry=self.registry, observers=observers, targets=targets, bd=BD, env=sandbox.env)
        self.executor = EpicRunExecutor(lambda: ["default"], registry=self.registry, observers=observers,
                                        connect=lambda _board: kbc.connect())

    def _bd_create(self, title, *args):
        return self.sandbox.bd("create", title, *args, "--silent").stdout.strip().splitlines()[-1]

    # -- the worker ---------------------------------------------------------------------
    def start_attempt(self):
        task = kb.claim_task(self.conn, self.task_id)
        assert task is not None
        boundary = rw.prepare_boundary(self.conn, board_root=self.home, task_id=self.task_id,
                                       attempt=task.current_run_id, checkout=self.checkout, image="img")
        for key, value in {**rw.worker_env(boundary), "HERMES_KANBAN_TASK": self.task_id,
                           "HERMES_KANBAN_DB": str(kb.kanban_db_path()),
                           "HERMES_KANBAN_RUN_ID": str(task.current_run_id),
                           "HERMES_KANBAN_CLAIM_LOCK": task.claim_lock}.items():
            self.monkeypatch.setenv(key, value)
        return task

    def end_blocked(self, discovery, **args):
        """The worker's last call: ``epic_run_handoff`` blocked on ``discovery``."""
        from tools import epic_run_handoff_tool as tool
        (self.checkout / "partial.txt").write_text("half done\n")
        out = json.loads(tool._handle({"summary": "stopped: blocked", "blocked_on_discovery": True,
                                       "blocking_discovery": discovery, **args}))
        assert out.get("ok"), out
        return out["handoff_id"]

    # -- the runner ---------------------------------------------------------------------
    def step(self):
        return runs.run_step(self.conn)

    def execute(self):
        self.executor.poll_once()
        assert self.executor.wait_idle(timeout=120)

    def later(self, seconds):
        now = runs._now() + seconds
        self.monkeypatch.setattr(runs, "_now", lambda: now)

    # -- reads --------------------------------------------------------------------------
    def task(self):
        return kb.get_task(self.conn, self.task_id)

    def events(self, kind):
        return [json.loads(r[0]) if r[0] else None for r in self.conn.execute(
            "SELECT payload FROM task_events WHERE task_id = ? AND kind = ? ORDER BY id", (self.task_id, kind))]

    def ended_run(self, attempt):
        row = self.conn.execute("SELECT outcome, status, metadata FROM task_runs WHERE id = ?", (attempt,)).fetchone()
        return row["outcome"], row["status"], json.loads(row["metadata"] or "{}")

    def charges(self):
        """Everything a charge shows up in."""
        row = self.conn.execute("SELECT consecutive_failures, last_failure_error FROM tasks WHERE id = ?",
                                (self.task_id,)).fetchone()
        return {"failures": (row["consecutive_failures"], row["last_failure_error"]),
                "gave_up": self.events("gave_up"), "budget": handoff.budget_history(self.conn, self.task_id),
                "rejected": self.events(handoff.REJECT_EVENT)}

    def commits(self):
        return int(subprocess.run(["git", "-C", str(self.checkout), "rev-list", "--count", "HEAD"],
                                  capture_output=True, text=True, check=True).stdout.strip())

    def show(self, issue_id):
        return json.loads(self.sandbox.bd("show", issue_id, "--json").stdout)[0]

    def comments(self):
        return [r[0] for r in self.conn.execute("SELECT body FROM task_comments WHERE task_id = ? ORDER BY id",
                                                (self.task_id,))]

    def close(self):
        self.executor.shutdown(wait=True)
        _restore_writable(self.shot.path)


@pytest.fixture
def world(conn, sandbox, tmp_path, monkeypatch):
    w = World(conn, sandbox, tmp_path, monkeypatch)
    try:
        yield w
    finally:
        w.close()


def _assert_parked_uncharged(world, attempt, hid, before):
    task = world.task()
    assert (task.status, task.current_run_id, task.claim_lock) == ("blocked", None, None)
    assert handoff.get_handoff(world.conn, hid)["status"] == blocked.BLOCKED
    outcome, status, meta = world.ended_run(attempt)
    assert (outcome, status) == ("blocked_on_discovery", "blocked")
    assert meta["end_cause"] == {"cause": "blocked_on_discovery", "free": False, "charged": False, "retry": False,
                                 "detail": meta["discovery_id"]}
    assert world.charges() == before
    # Nothing was committed or verified: no commit action, and the checkout's history is untouched.
    assert [a for a in runs.list_actions(world.conn, world.run_id) if a["kind"] == "commit"] == []
    assert world.commits() == 1
    # A sticky block: the dispatcher's recompute never promotes it.
    kb.recompute_ready(world.conn)
    assert world.task().status == "blocked"


# --------------------------------------------------------------------------
# Under an existing criterion: wait for the filed child, then resume
# --------------------------------------------------------------------------

def test_blocked_under_an_existing_criterion_waits_for_the_filed_child_and_resumes(world):
    task = world.start_attempt()
    # The worker on Logout finds Login's confirmed criterion failing and cannot go on.
    hid = world.end_blocked({"text": "Password login fails after the session change", "criterion": f"{world.a}#c1"})
    req = handoff.get_handoff(world.conn, hid)
    [item] = json.loads(req["discoveries"])
    assert (req["status"], item["item_id"], item["blocking"], item["criterion"]) == (
        "requested", f"{hid}.d1", True, f"{world.a}#c1")
    did = disc.discovery_id(hid, item["item_id"])
    before = world.charges()

    world.step()  # the worker has exited: parked, and the discovery recorded with its filing reserved
    _assert_parked_uncharged(world, task.current_run_id, hid, before)
    assert disc.get_discovery(world.conn, did)["status"] == "recorded"
    assert incomplete.outstanding(world.conn, world.run_id) == [
        f"card {world.task_id} waits for discovery {did} to be filed"]

    world.execute()  # files the Beads child under Login; Logout depends on it
    world.step()     # the filing is settled; the child's status is read next
    row = disc.get_discovery(world.conn, did)
    assert (row["kind"], row["status"]) == ("criterion", "filed")
    child = row["beads_id"]
    assert world.show(child).get("parent") == world.a
    assert child in {d["id"] for d in world.show(world.b).get("dependencies") or []}
    world.execute()  # the child is still open
    world.step()
    assert world.task().status == "blocked"
    # The run itself can still settle this, so it does not turn incomplete meanwhile.
    assert incomplete.outstanding(world.conn, world.run_id) == [
        f"card {world.task_id} waits for Beads child {child} of discovery {did} to close"]

    world.sandbox.bd("close", child, "--reason", "fixed under the login criterion")
    world.later(disc.FILE_RETRY_SECONDS + 1)  # the next read after its back-off
    world.step()
    world.execute()
    world.step()

    resumed = world.task()
    assert resumed.status == "ready" and world.charges() == before
    assert handoff.get_handoff(world.conn, hid)["status"] == blocked.RESUMED
    assert world.events("unblocked")[-1]["resumed_after_discovery"] == did
    assert any(child in c and "closed" in c for c in world.comments())
    assert incomplete.outstanding(world.conn, world.run_id) == [f"card {world.task_id} ({world.b}) is ready"]
    reads = [a for a in runs.list_actions(world.conn, world.run_id) if a["kind"] == "observe"]
    assert [a["action_key"] for a in reads] == [blocked.observe_key(did, 1), blocked.observe_key(did, 2)]
    # The issue runs again: a new attempt claims the card.
    again = kb.claim_task(world.conn, world.task_id)
    assert again is not None and again.current_run_id != task.current_run_id


# --------------------------------------------------------------------------
# A new obligation: one question, no charge
# --------------------------------------------------------------------------

def test_blocked_on_a_new_obligation_raises_one_question_and_is_not_charged(world):
    task = world.start_attempt()
    hid = world.end_blocked({"text": "Logout must also revoke API tokens to be safe", "required": True},
                            discoveries=["The logout docs are stale"])
    did = disc.discovery_id(hid, f"{hid}.d2")  # after the ordinary discovery
    before = world.charges()

    for _ in range(3):  # later passes ask nothing new
        world.step()
        world.execute()
    world.step()
    _assert_parked_uncharged(world, task.current_run_id, hid, before)

    [question] = runs.list_questions(world.conn, world.run_id)
    assert (question["question_key"], question["kind"], question["status"]) == (
        f"discovery:{did}", "new_obligation", "pending")
    assert (question["task_id"], question["issue_id"]) == (world.task_id, world.b)
    assert "revoke API tokens" in question["body"] and "waits for your answer" in question["body"]
    assert disc.get_discovery(world.conn, did)["status"] == "asked"
    # The owner decides: the run does not count this as something it can settle itself.
    assert incomplete.outstanding(world.conn, world.run_id) == []
    # Blocked on a discovery, not parked (hermes-agent-dkt.68): the run stays active, and the
    # question is the owner's only message.
    assert incomplete.parked_issues(world.conn, world.run_id) == []
    (held,) = incomplete.blocked_issues(world.conn, world.run_id)
    assert held["cause"] == incomplete.DISCOVERY and "question" in held["why"]
    assert runs.get_run(world.conn, world.run_id)["status"] == "active"
    assert world.conn.execute("SELECT COUNT(*) FROM epic_run_messages WHERE run_id = ? AND kind = 'blocker'",
                              (world.run_id,)).fetchone()[0] == 0

    outcome = chat.answer_question(world.conn, world.run_id, "No, leave tokens to a follow-up")
    assert outcome["outcome"] == "applied"
    world.step()
    assert world.task().status == "ready" and world.charges() == before
    assert handoff.get_handoff(world.conn, hid)["status"] == blocked.RESUMED
    assert any("leave tokens to a follow-up" in c for c in world.comments())
    assert len(runs.list_questions(world.conn, world.run_id)) == 1


# --------------------------------------------------------------------------
# The tool's own checks
# --------------------------------------------------------------------------

def test_a_blocked_ending_needs_its_discovery(world):
    from tools import epic_run_handoff_tool as tool
    world.start_attempt()
    out = json.loads(tool._handle({"summary": "s", "blocked_on_discovery": True}))
    assert "error" in out and "discovery" in out["error"]
    out = json.loads(tool._handle({"summary": "s", "blocking_discovery": {"text": "x"}}))
    assert "error" in out and "blocked_on_discovery" in out["error"]
    assert handoff.list_handoffs(world.conn, task_id=world.task_id) == []
