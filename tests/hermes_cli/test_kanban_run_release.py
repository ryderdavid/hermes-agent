"""Releasing dependants on verified integration, and an idempotent Beads close
(hermes-agent-dkt.22, task 4.2).

Spec: beads-epic-runner design Decision 8 ("Releasing dependants") and Decision 6 ("Done means
integrated"); requirement "Done means integrated", scenarios "Accepted but not integrated" and
"A restart between integration and closeout".

Acceptance: issue A -> B, with a restart between A's integration and its Beads close. B becomes
ready, and A is closed exactly once. These tests drive the real run step, executor, private
combined build and ``git update-ref`` (the integration world of 4.1), and a real ``bd`` board in a
disposable repository under pytest's tmp dir, with bd's ``HOME`` and ``TMPDIR`` pointed there.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from gateway import epic_run_beads_close as gw_close
from gateway.epic_run_executor import (DEFAULT_OBSERVERS, DEFAULT_REGISTRY, ActionKindRegistry, EpicRunExecutor,
                                       ObserverRegistry)
from hermes_cli import beads_close as bcl
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_epic_runs as runs
from hermes_cli import kanban_run_admission as adm
from hermes_cli import kanban_run_handoff as handoff
from hermes_cli import kanban_run_integrate as ri
from hermes_cli import kanban_run_release as rel
from hermes_cli import kanban_run_verify as rv
from hermes_cli.kanban_run_cards import create_run_card
from tests.hermes_cli.test_epic_run_beads_claims import BD, Recorder
from tests.hermes_cli.test_kanban_run_integrate import FEATURE, REF, IntegrateWorld
from tests.hermes_cli.test_kanban_run_verify import LocalContext
from tests.hermes_cli.test_kanban_run_verify import conn, kanban_home  # fixtures

pytestmark = [pytest.mark.usefixtures("epic_beads_healthy"),
              pytest.mark.skipif(BD is None, reason="bd is not installed")]

A, B = "ep-1.1", "ep-1.2"
ACTOR = "hermes-epic-test"


class BeadsBoard:
    """A disposable HOME/TMPDIR holding one git repository with a Beads board (prefix ``ep``)."""

    def __init__(self, root: Path):
        self.root = root.resolve()
        home = self.root / "home"
        (home / ".config" / "bd").mkdir(parents=True)
        (home / ".config" / "bd" / "config.yaml").write_text(
            "metrics:\n  disabled: true\n  notice_shown: true\n", encoding="utf-8")
        (home / ".gitconfig").write_text(
            "[user]\n\tname = Test\n\temail = test@example.invalid\n[init]\n\tdefaultBranch = main\n",
            encoding="utf-8")
        path = os.pathsep.join([str(Path(BD).parent), "/usr/bin", "/bin", os.environ.get("PATH", "")])
        self.env = {"HOME": str(home), "TMPDIR": str(self.root), "GIT_CONFIG_NOSYSTEM": "1",
                    "BD_NON_INTERACTIVE": "1", "PATH": path}
        self.repo = self.root / "repo"
        self.run(["git", "init", "-q", str(self.repo)], self.root)
        self.run(["git", "commit", "-q", "--allow-empty", "-m", "init"], self.repo)
        self.bd("init", "--non-interactive", "--prefix", "ep", "--skip-agents", "--skip-hooks")

    def run(self, argv, cwd, check=True):
        proc = subprocess.run(argv, cwd=cwd, env={**os.environ, **self.env}, capture_output=True,
                              text=True, timeout=180, stdin=subprocess.DEVNULL, check=False)
        if check and proc.returncode != 0:
            raise AssertionError(f"{argv} failed: {proc.stderr or proc.stdout}")
        return proc

    def bd(self, *args, check=True):
        return self.run([BD, *args], self.repo, check=check)

    def create(self, issue_id: str, title: str) -> str:
        return self.bd("create", title, "--id", issue_id, "--silent").stdout.strip().splitlines()[-1]

    def show(self, issue_id: str) -> dict:
        return json.loads(self.bd("show", issue_id, "--json").stdout)[0]


def closes(recorder: Recorder, issue_id: str) -> int:
    return sum(1 for argv in recorder.calls if "close" in argv and issue_id in argv)


class ReleaseWorld(IntegrateWorld):
    """The integration world (issue A = ``ep-1.1``, whose probe passes once ``feature.txt``
    exists), plus issue B = ``ep-1.2`` that depends on A, a real Beads board holding both, and an
    executor with the ``close`` kind wired to that board."""

    def __init__(self, conn, home, tmp_path, monkeypatch, beads: BeadsBoard):
        super().__init__(conn, home, tmp_path, monkeypatch)
        self.beads = beads
        self.recorder = Recorder()
        with kb.write_txn(conn):
            conn.execute("UPDATE epic_runs SET terms = ? WHERE id = ?", (json.dumps({
                "repo": {"path": str(self.repo), "fork_branch": "integration"},
                # The run integrates onto its own branch (hermes-agent-dkt.43).
                "integration_ref": "refs/heads/integration", "integration_branch": "integration",
                "required": [{"issue_id": A, "depends_on": []}, {"issue_id": B, "depends_on": [A]}],
                "beads": {"actor": ACTOR, "repo_path": str(beads.repo)},
                "snapshot": {"change_dir": str(tmp_path / "openspec" / "changes" / "demo-change")},
            }), self.run_id))
            conn.execute("INSERT INTO epic_run_requirements (run_id, issue_id, created_at, updated_at) "
                         "VALUES (?, ?, 0, 0)", (self.run_id, B))
        self.a_task = self.task_id
        self.b_task = create_run_card(conn, run_id=self.run_id, issue_id=B, title=B, assignee="worker")

    def executor(self):
        registry, observers = ActionKindRegistry(), ObserverRegistry()
        for kind in ("commit", "verify", "integrate"):
            registry.register(kind, DEFAULT_REGISTRY.get(kind))
        for kind in ("commit", "integrate"):
            observers.register(kind, DEFAULT_OBSERVERS.get(kind))
        gw_close.install(registry=registry, observers=observers, bd=BD, env=self.beads.env, runner=self.recorder)
        ex = EpicRunExecutor(lambda: [kb.DEFAULT_BOARD], registry=registry, observers=observers)
        self.executors.append(ex)
        return ex

    def b(self):
        return kb.get_task(self.conn, self.b_task)

    def closes(self):
        return [a for a in runs.list_actions(self.conn, self.run_id) if a["kind"] == rel.CLOSE_KIND]

    def tick(self):
        """The dispatcher's order: run step, then promotion."""
        runs.run_step(self.conn)
        kb.recompute_ready(self.conn)


@pytest.fixture(autouse=True)
def installed(monkeypatch):
    saved_phases, saved_rules = dict(runs._PHASES), dict(runs._ACTION_RULES)
    saved_hooks = dict(ri._INTEGRATED_HOOKS)
    handoff.install()
    rv.install()
    ri.install()
    rel.install()
    monkeypatch.setattr(rv, "open_context", LocalContext)
    monkeypatch.setattr(ri, "open_context", LocalContext)
    monkeypatch.setattr(LocalContext, "preflight_error", None)
    monkeypatch.setattr(LocalContext, "commands", [])
    try:
        yield
    finally:
        runs._PHASES.clear()
        runs._PHASES.update(saved_phases)
        runs._ACTION_RULES.clear()
        runs._ACTION_RULES.update(saved_rules)
        ri._INTEGRATED_HOOKS.clear()
        ri._INTEGRATED_HOOKS.update(saved_hooks)


@pytest.fixture
def world(conn, kanban_home, tmp_path, monkeypatch):
    beads = BeadsBoard(tmp_path / "beads")
    beads.create(A, "issue A")
    beads.create(B, "issue B")
    beads.bd("dep", "add", B, A)
    w = ReleaseWorld(conn, kanban_home, tmp_path, monkeypatch, beads)
    try:
        yield w
    finally:
        w.close()


def _integrated_with_close_reserved(world) -> str:
    """A is handed off and accepted (B still waits), then integrated: its card is done and its
    Beads close is reserved, not yet run. Returns the integrated SHA."""
    world.tick()
    assert kb.parent_ids(world.conn, world.b_task) == [world.a_task]  # the Beads dependency, on the board
    assert world.b().status == "todo"

    handoff_id = world.hand_off(FEATURE, rounds=2)
    assert world.row(handoff_id)["status"] == handoff.ACCEPTED
    world.tick()
    # Accepted but not integrated: A stays in review and B does not become ready.
    assert world.task().status == "review" and world.b().status == "todo"
    assert rel.readiness(world.conn, world.run_id)[B] == {"ready": False, "waiting_on": [f"{A} is not integrated yet"]}

    world.drive(1)  # the integrate runs; the next step accepts it
    sha = world.ref()
    assert world.row(handoff_id)["status"] == handoff.INTEGRATED and world.task().status == "done"
    assert world.head() == sha
    (close,) = world.closes()
    assert close["status"] == "reserved" and close["expected_head"] is None
    assert close["action_key"] == rel.close_key(A, 1)
    inputs = runs.action_inputs(close)
    assert inputs["integrated_sha"] == sha and sha in inputs["reason"]
    assert inputs["reason"].endswith(" spec: demo-change")  # the close names its OpenSpec change
    assert inputs["evidence"]["criteria"] == ["feature file exists"]
    assert world.beads.show(A)["status"] == "open"  # nothing is written to Beads under the board lock
    return sha


def _b_is_released(world):
    world.tick()
    assert world.b().status == "ready"
    assert rel.readiness(world.conn, world.run_id)[B] == {"ready": True, "waiting_on": []}
    assert adm.check_claim(world.conn, world.b_task) is None
    claimed = kb.claim_task(world.conn, world.b_task)
    assert claimed is not None and claimed.status == "running"


# --------------------------------------------------------------------------
# Acceptance: a restart between A's integration and its Beads close
# --------------------------------------------------------------------------

def test_a_restart_before_the_close_ran_releases_b_and_closes_a_once(world, monkeypatch):
    sha = _integrated_with_close_reserved(world)
    # B is released by the integration itself, not by the close.
    world.tick()
    assert world.b().status == "ready"
    released = world.events(rel.RELEASED_EVENT)
    assert released == [{"issue_id": A, "integrated_sha": sha, "dependants": [B]}]

    # A gateway claimed the close and died before running it.
    (claimed,) = runs.claim_actions(world.conn, executor_id="exec-dead", kinds=[rel.CLOSE_KIND])
    step = runs.run_step(world.conn, startup=True)  # the restart: the close is held unknown
    assert claimed["id"] in step.unknown
    world.drive(1)  # the settle observation reads A's status: still open, so nothing was written
    first = world.closes()[0]
    assert (first["status"], first["outcome"]) == ("accepted", "failed")
    assert runs.action_result(first)["observation"]["status"] == "open"
    assert world.beads.show(A)["status"] == "open" and closes(world.recorder, A) == 0

    # After the back-off the next round closes it.
    later = runs._now() + rel.CLOSE_RETRY_SECONDS + 1
    monkeypatch.setattr(runs, "_now", lambda: later)
    world.drive(2)
    issue = world.beads.show(A)
    assert issue["status"] == "closed" and sha in issue["close_reason"]
    closed_at = issue["closed_at"]
    assert [a["action_key"] for a in world.closes()] == [rel.close_key(A, 1), rel.close_key(A, 2)]
    assert rel.close_state(world.conn, world.run_id, A) == "closed"

    world.drive(3)  # later ticks reserve nothing more and close nothing again
    assert len(world.closes()) == 2 and closes(world.recorder, A) == 1
    assert world.beads.show(A)["closed_at"] == closed_at
    assert [e["closed"] for e in world.events(rel.CLOSE_EVENT)] == [False, True]
    assert world.beads.show(B)["status"] == "open"  # B is not closed by A's close
    _b_is_released(world)


def test_a_restart_after_the_close_ran_in_beads_settles_it_without_closing_again(world):
    sha = _integrated_with_close_reserved(world)
    # A gateway claimed the close, closed A in Beads and died before recording it.
    (claimed,) = runs.claim_actions(world.conn, executor_id="exec-dead", kinds=[rel.CLOSE_KIND])
    inputs = runs.action_inputs(claimed)
    dead = Recorder()
    done = bcl.close_issue(inputs["repo_path"], A, inputs["actor"], inputs["reason"], bd=BD,
                           env=world.beads.env, runner=dead)
    assert done.closed and not done.found_existing and closes(dead, A) == 1
    closed_at = world.beads.show(A)["closed_at"]

    step = runs.run_step(world.conn, startup=True)  # the restart
    assert claimed["id"] in step.unknown
    world.drive(3)  # the observation reads A's status: closed, so the close succeeded

    (close,) = world.closes()
    assert (close["status"], close["outcome"]) == ("accepted", "succeeded")
    assert runs.action_result(close)["observation"]["status"] == "closed"
    assert closes(world.recorder, A) == 0  # the restarted gateway never asked bd to close it
    issue = world.beads.show(A)
    assert issue["status"] == "closed" and issue["closed_at"] == closed_at and sha in issue["close_reason"]
    (event,) = world.events(rel.CLOSE_EVENT)
    assert event["closed"] is True and event["recovered"] is True
    _b_is_released(world)


# --------------------------------------------------------------------------
# Done alone releases nothing; no close without evidence on the integrated revision
# --------------------------------------------------------------------------

def test_a_done_prerequisite_without_an_integration_record_releases_nothing(world):
    world.tick()
    with kb.write_txn(world.conn):  # A's card done by some other path; no integration was recorded
        world.conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (world.a_task,))
    world.tick()
    assert world.b().status == "todo"
    refusal = adm.check_claim(world.conn, world.b_task)
    assert refusal.reason == adm.DEPENDENCY and f"{A} is not integrated yet" in refusal.detail
    assert adm.parallelism_status(world.conn, world.run_id)["next_waiting"]["detail"] == (
        f"waiting on {A} is not integrated yet")

    # Forced to ready, it is still refused at the claim, and the next step holds it again.
    with kb.write_txn(world.conn):
        world.conn.execute("UPDATE tasks SET status = 'ready' WHERE id = ?", (world.b_task,))
    assert kb.claim_task(world.conn, world.b_task) is None
    world.tick()
    assert world.b().status == "todo"
    assert world.events("dependency_wait", world.b_task)[-1]["reason"] == rel.WAIT_REASON
    assert world.closes() == []


def test_an_integration_record_without_accepted_evidence_releases_nothing_and_closes_nothing(world):
    world.tick()
    with kb.write_txn(world.conn):  # an integrated_sha the run's records cannot vouch for
        world.conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (world.a_task,))
        world.conn.execute("UPDATE epic_run_requirements SET integrated_sha = ? WHERE run_id = ? AND issue_id = ?",
                           ("f" * 40, world.run_id, A))
    world.tick()
    assert world.b().status == "todo"
    assert "does not contain" in rel.readiness(world.conn, world.run_id)[B]["waiting_on"][0]

    # In the head's recorded lineage, but with no accepted integrate for it: B is ready, A is not closed.
    with kb.write_txn(world.conn):
        world.conn.execute("UPDATE epic_runs SET expected_head = ? WHERE id = ?", ("f" * 40, world.run_id))
        runs._insert_event(world.conn, world.run_id, "head_moved", {"expected_head": "f" * 40, "from": world.base})
    world.tick()
    assert world.b().status == "ready"
    assert world.closes() == [] and rel.integration_evidence(world.conn, world.run_id, A, "f" * 40) is None
    assert world.beads.show(A)["status"] == "open"


# --------------------------------------------------------------------------
# A head moved other than by an integration (hermes-agent-dkt.47)
# --------------------------------------------------------------------------

def test_a_non_integration_head_move_keeps_an_integrated_prerequisite_counted(world):
    sha = _integrated_with_close_reserved(world)
    world.tick()
    assert world.b().status == "ready"

    # The owner resolves an integration_held question by resetting the run's head onto a later
    # commit of the branch: not an integration. The move records where the head moved from, but
    # vouches for nothing, so readiness asks Git, which says the new head contains A.
    moved = world.advance_branch({"other.txt": "other\n"})
    assert world.head() == moved
    assert world.events("head_moved")[-1] == {"expected_head": moved, "from": sha, "contains_from": False}
    assert sha not in rel.head_lineage(world.conn, runs.get_run(world.conn, world.run_id))
    world.tick()
    assert world.b().status == "ready"
    assert rel.readiness(world.conn, world.run_id)[B] == {"ready": True, "waiting_on": []}
    assert adm.check_claim(world.conn, world.b_task) is None


def test_a_head_reset_to_before_the_integration_holds_the_dependant(world):
    sha = _integrated_with_close_reserved(world)
    world.tick()
    assert world.b().status == "ready"

    # Reset back to the base: the move records ``from`` the integrated SHA, but that is no ancestry
    # link, and Git says the base does not contain A. B waits again.
    runs.set_expected_head(world.conn, world.run_id, world.base)
    world.tick()
    assert world.b().status == "todo"
    (waiting,) = rel.readiness(world.conn, world.run_id)[B]["waiting_on"]
    assert "does not contain" in waiting and sha[:12] in waiting

    # Forward again to the integrated SHA: its own recorded lineage still counts.
    runs.set_expected_head(world.conn, world.run_id, sha)
    world.tick()
    assert world.b().status == "ready"


def test_a_vouched_head_move_is_followed_without_git_and_an_unvouched_one_fails_closed(world):
    sha = _integrated_with_close_reserved(world)
    not_a_commit = "e" * 40
    runs.set_expected_head(world.conn, world.run_id, not_a_commit)  # Git cannot answer for it
    assert "does not contain" in rel.readiness(world.conn, world.run_id)[B]["waiting_on"][0]

    runs.set_expected_head(world.conn, world.run_id, "d" * 40, contains_from=True)
    run = runs.get_run(world.conn, world.run_id)
    assert rel.head_lineage(world.conn, run) == ["d" * 40, not_a_commit]  # the unvouched link stops it
    runs.set_expected_head(world.conn, world.run_id, sha)
    runs.set_expected_head(world.conn, world.run_id, "c" * 40, contains_from=True)
    run = runs.get_run(world.conn, world.run_id)
    assert sha in rel.head_lineage(world.conn, run)
    assert rel.readiness(world.conn, world.run_id)[B] == {"ready": True, "waiting_on": []}


# --------------------------------------------------------------------------
# The bd side
# --------------------------------------------------------------------------

def test_close_issue_reads_first_and_never_closes_twice(tmp_path):
    beads = BeadsBoard(tmp_path / "beads")
    issue = beads.create("ep-9", "close me")
    rec = Recorder()
    assert bcl.read_close(str(beads.repo), issue, bd=BD, env=beads.env).outcome == "failed"  # open
    first = bcl.close_issue(str(beads.repo), issue, ACTOR, "integrated at abc", bd=BD, env=beads.env, runner=rec)
    assert first.closed and not first.found_existing and first.close_reason == "integrated at abc"
    again = bcl.close_issue(str(beads.repo), issue, ACTOR, "integrated at def", bd=BD, env=beads.env, runner=rec)
    assert again.closed and again.found_existing and again.close_reason == "integrated at abc"
    assert closes(rec, issue) == 1
    assert bcl.read_close(str(beads.repo), issue, bd=BD, env=beads.env).closed

    missing = bcl.close_issue(str(beads.repo), "ep-404", ACTOR, "x", bd=BD, env=beads.env, runner=rec)
    assert missing.outcome == "failed" and closes(rec, "ep-404") == 0  # nothing written
    assert bcl.read_close(str(beads.repo), "ep-404", bd=BD, env=beads.env).outcome == "unknown"


def test_the_integration_branch_is_untouched_by_release(world):
    """Releasing and closing read and write only the board and Beads: the ref is integration's."""
    sha = _integrated_with_close_reserved(world)
    world.drive(2)
    assert world.beads.show(A)["status"] == "closed"
    assert subprocess.run(["git", "-C", str(world.repo), "rev-parse", REF], capture_output=True, text=True,
                          check=True).stdout.strip() == sha


def test_the_close_reason_names_the_runs_openspec_change_only_when_it_has_one():
    evidence = {"integrated_sha": "abc123", "criteria": ["tests pass"]}
    assert rel._close_reason("run-1", A, evidence, "thread-composer-tray").endswith(
        "passed on that revision. spec: thread-composer-tray")
    assert "spec:" not in rel._close_reason("run-1", A, evidence)
    row = {"terms": json.dumps({"snapshot": {"change_dir": "/r/openspec/changes/thread-composer-tray/"}})}
    assert rel.run_spec_change(row) == "thread-composer-tray"
    assert rel.run_spec_change({"terms": json.dumps({"snapshot": {"change_dir": None}})}) is None
    assert rel.run_spec_change({"terms": None}) is None
