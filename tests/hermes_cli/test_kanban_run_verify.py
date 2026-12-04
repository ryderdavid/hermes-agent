"""Verification of stamped run handoffs in a separate context (hermes-agent-dkt.18, task 3.3).

Spec: beads-epic-runner design Decision 7; requirement "Verification runs where the candidate
cannot reach". These tests drive the real run step, executor, clone and gate, with a local
stand-in for the sealed container. The container boundary itself (no credentials, no board) is
proven against real Docker in tests/integration/test_run_verify_container.py.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_epic_runs as runs
from hermes_cli import kanban_epic_snapshot as snap
from hermes_cli import kanban_run_handoff as handoff
from hermes_cli import kanban_run_verify as rv
from hermes_cli import kanban_run_verify_context as rvc
from hermes_cli.kanban_run_cards import create_run_card
from tests.hermes_cli.test_kanban_run_handoff import World
from tests.hermes_cli.test_kanban_run_worker import _git, add_worktree

CHECK = "sh scripts/check.sh"
CRITERION = "feature file exists"
PROBE = "test -f feature.txt"


@pytest.fixture(autouse=True)
def _beads_healthy(monkeypatch):
    """These tests are not about Beads health: treat every run's Beads as healthy.
    (The real hook refuses a run card until its run has a healthy Beads check.)"""
    from hermes_cli import kanban_run_admission as _adm
    monkeypatch.setattr(_adm, "_DEFAULT_CHECKS_INSTALLED", True)
    monkeypatch.setitem(_adm._CHECKS, "beads_health", (_adm.BEADS_UNAVAILABLE, lambda conn, member: None))


def make_verify_repo(root: Path) -> tuple[Path, str]:
    """A repo whose frozen check runs every ``tests/*.sh`` the candidate carries."""
    repo = root / "repo"
    (repo / "scripts").mkdir(parents=True)
    (repo / "tests").mkdir()
    _git(repo.parent, "init", "-q", "-b", "main", str(repo))
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.invalid")
    (repo / "scripts" / "check.sh").write_text('set -e\nfor t in tests/*.sh; do sh "$t"; done\necho checks-ok\n')
    (repo / "tests" / "test_base.sh").write_text("echo base-ok\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD").strip()
    change = repo / "openspec" / "changes" / "demo"
    change.mkdir(parents=True)
    (change / "design.md").write_text("# untracked design\n")
    return repo, base


REQUIRED_SET = [{"issue_id": "ep-1.1",
                 "criteria": [CRITERION, {"text": "staging shows it",
                                          "probe": {"where": "staging", "command": "exit 9"}}],
                 "probes": [PROBE]}]


class VerifyWorld(World):
    def __init__(self, conn, home, tmp_path, monkeypatch):
        self.conn, self.home, self.monkeypatch = conn, home, monkeypatch
        self.repo, self.base = make_verify_repo(tmp_path)
        self.run_id = runs.create_run(conn, epic_id="ep-1", base_sha=self.base, repo=str(self.repo))
        self.shot = snap.freeze_snapshot(
            conn, self.run_id, board_root=home, repo=self.repo, change_dir=self.repo / "openspec" / "changes" / "demo",
            check_paths=["scripts/check.sh"], check_commands=[CHECK], required_set=REQUIRED_SET)
        self.checkout = add_worktree(self.repo, "t1", self.base)
        with kb.write_txn(conn):
            conn.execute("INSERT INTO epic_run_requirements (run_id, issue_id, created_at, updated_at) "
                         "VALUES (?, 'ep-1.1', 0, 0)", (self.run_id,))
        self.task_id = create_run_card(conn, run_id=self.run_id, issue_id="ep-1.1", title="ep-1.1",
                                       assignee="worker", workspace_kind="worktree",
                                       workspace_path=str(self.checkout))
        self.executors = []

    def hand_off(self, files: dict[str, str], rounds: int = 4) -> str:
        """A worker attempt that writes ``files`` and requests a handoff; then the runner commits,
        stamps and verifies it."""
        self.start_attempt()
        for rel, text in files.items():
            (self.checkout / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.checkout / rel).write_text(text)
        saved = self.request()
        assert saved["ok"], saved
        self.drive(rounds)
        return saved["handoff_id"]

    def row(self, handoff_id):
        return handoff.get_handoff(self.conn, handoff_id)

    def verify_actions(self):
        return [a for a in runs.list_actions(self.conn, self.run_id) if a["kind"] == "verify"]


class LocalContext:
    """Stands in for the sealed container: runs each command in the clone with a scrubbed env."""

    preflight_error: str | None = None
    commands: list = []

    def __init__(self, config, clone, *, label):
        self.config, self.clone, self.label = config, Path(clone), label

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return None

    def preflight(self):
        if LocalContext.preflight_error:
            raise rvc.VerifyContextError(LocalContext.preflight_error)

    def execute(self, command, cwd, timeout):
        LocalContext.commands.append((command, str(cwd)))
        proc = subprocess.run(command, shell=True, cwd=str(cwd), timeout=timeout, text=True,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              env={"PATH": os.environ["PATH"], "HOME": str(self.clone.parent)}, check=False)
        return proc.returncode, proc.stdout, False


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
def installed(monkeypatch):
    saved_phases, saved_rules = dict(runs._PHASES), dict(runs._ACTION_RULES)
    handoff.install()
    rv.install()
    monkeypatch.setattr(rv, "open_context", LocalContext)
    monkeypatch.setattr(LocalContext, "preflight_error", None)
    monkeypatch.setattr(LocalContext, "commands", [])
    try:
        yield
    finally:
        runs._PHASES.clear()
        runs._PHASES.update(saved_phases)
        runs._ACTION_RULES.clear()
        runs._ACTION_RULES.update(saved_rules)


@pytest.fixture
def world(conn, kanban_home, tmp_path, monkeypatch):
    w = VerifyWorld(conn, kanban_home, tmp_path, monkeypatch)
    try:
        yield w
    finally:
        w.close()


# --------------------------------------------------------------------------
# Acceptance: a passing handoff is accepted, with evidence bound to the SHAs and the digest
# --------------------------------------------------------------------------

def test_a_passing_handoff_is_accepted_with_evidence_bound_to_shas_and_digest(world):
    handoff_id = world.hand_off({"feature.txt": "feature\n", "tests/test_feature.sh": "test -f feature.txt\n"})
    row = world.row(handoff_id)
    assert row["status"] == handoff.ACCEPTED, (row["status"], row["reason"])
    assert world.task().status == "review"  # accepted stays in review until integrated

    verdict = json.loads(row["verdict"])
    assert verdict["passed"] is True
    assert (verdict["candidate_sha"], verdict["expected_base"], verdict["probe_digest"]) == (
        row["candidate_commit"], world.base, world.shot.digest)
    assert verdict["candidate_sha"] == world.head()
    assert verdict["ancestry"] is True
    assert verdict["changed_paths"] == ["feature.txt", "tests/test_feature.sh"]
    probe_label = f"probe for '{CRITERION}' (`{PROBE}`)"
    assert verdict["checks"] == {f"check `{CHECK}`": True, probe_label: True}
    assert "checks-ok" in verdict["outputs"][f"check `{CHECK}`"]["output_tail"]
    assert verdict["probes"] == [{"criterion": CRITERION, "command": PROBE, "passed": True}]

    # The staging probe is delivery's, never run here; checks ran in the clone, not the checkout.
    assert [c for c, _ in LocalContext.commands] == [CHECK, PROBE]
    clone_dirs = {cwd for _, cwd in LocalContext.commands}
    assert len(clone_dirs) == 1 and str(world.checkout) not in clone_dirs
    assert not Path(next(iter(clone_dirs))).exists()  # the clone is removed afterwards
    assert world.commits() == 2  # verification made no commit

    action = world.verify_actions()[0]
    assert action["action_key"] == f"verify:{handoff_id}:1" and action["expected_head"] is None
    # The budget's progress test reads the verdict's checks.
    assert handoff.budget_history(world.conn, world.task_id)[0].checks == {
        f"check `{CHECK}`": True, probe_label: True}


# --------------------------------------------------------------------------
# Acceptance: a failing handoff returns to ready with the check named
# --------------------------------------------------------------------------

def test_a_failing_check_returns_the_card_to_ready_with_the_check_named(world):
    handoff_id = world.hand_off({"feature.txt": "x\n", "tests/test_bad.sh": "echo boom; exit 3\n"})
    row = world.row(handoff_id)
    reason = f"check `{CHECK}` failed (exit 3)"
    assert (row["status"], row["reason"]) == (handoff.REJECTED, reason)
    task = world.task()
    assert task.status == "ready" and task.consecutive_failures == 1
    assert reason in task.last_failure_error
    rejected = world.events(handoff.REJECT_EVENT)
    assert [(e["handoff_id"], e["reason"], e["status"]) for e in rejected] == [(handoff_id, reason, "ready")]
    verdict = json.loads(row["verdict"])
    assert verdict["failed"] == f"check `{CHECK}`"
    assert "boom" in verdict["outputs"][f"check `{CHECK}`"]["output_tail"]


def test_a_failing_checkout_probe_names_its_criterion(world):
    handoff_id = world.hand_off({"other.txt": "no feature here\n"})
    row = world.row(handoff_id)
    assert row["status"] == handoff.REJECTED
    assert row["reason"] == f"probe for '{CRITERION}' (`{PROBE}`) failed (exit 1)"
    assert world.task().status == "ready"


def test_a_candidate_that_does_not_descend_from_its_base_is_rejected(world):
    side = world.repo / ".worktrees" / "side"
    _git(world.repo, "worktree", "add", "-q", "--detach", str(side), world.base)
    (side / "elsewhere.txt").write_text("x\n")
    _git(side, "add", "-A")
    _git(side, "commit", "-q", "-m", "unrelated")
    unrelated = _git(side, "rev-parse", "HEAD").strip()
    with kb.write_txn(world.conn):  # the attempt's expected base is a commit the candidate lacks
        world.conn.execute("UPDATE epic_runs SET base_sha = ? WHERE id = ?", (unrelated, world.run_id))
    handoff_id = world.hand_off({"feature.txt": "x\n"})
    row = world.row(handoff_id)
    assert row["status"] == handoff.REJECTED
    assert row["reason"].startswith("candidate ") and "does not descend from its expected base" in row["reason"]
    verdict = json.loads(row["verdict"])
    assert verdict["ancestry"] is False and verdict["expected_base"] == unrelated
    assert LocalContext.commands == []  # no candidate code ran


def test_a_candidate_that_changes_a_frozen_check_file_is_rejected(world):
    handoff_id = world.hand_off({"feature.txt": "x\n", "scripts/check.sh": "exit 0\n"})
    row = world.row(handoff_id)
    assert row["status"] == handoff.REJECTED
    assert row["reason"] == "the candidate changed scripts/check.sh, a check file frozen from the base"
    assert json.loads(row["verdict"])["changed_paths"] == ["feature.txt", "scripts/check.sh"]
    assert LocalContext.commands == []


def test_an_unreadable_git_status_fails_closed(world):
    # The candidate's test corrupts the clone's index (the sealed container mounts .git
    # read-only, so there it fails outright); the gate must not read that as a clean tree.
    handoff_id = world.hand_off({"feature.txt": "x\n", "tests/test_corrupt.sh": "printf garbage > .git/index\n"})
    row = world.row(handoff_id)
    assert row["status"] == handoff.REJECTED
    assert "git status could not be read" in row["reason"], row["reason"]
    assert world.task().status == "ready"
    assert json.loads(row["verdict"])["failed"] == "git status"


# --------------------------------------------------------------------------
# No verdict: verification that could not run, and a verdict that does not bind
# --------------------------------------------------------------------------

def test_verification_that_cannot_run_charges_nothing_and_asks_after_its_rounds(world):
    LocalContext.preflight_error = "the verification clone is not visible inside the container"
    handoff_id = world.hand_off({"feature.txt": "x\n"}, rounds=6)
    row = world.row(handoff_id)
    assert row["status"] == handoff.STAMPED and world.task().status == "review"
    assert world.task().consecutive_failures == 0
    actions = world.verify_actions()
    assert [a["action_key"] for a in actions] == [f"verify:{handoff_id}:{n}" for n in (1, 2, 3)]
    assert all(a["outcome"] == "failed" and "not visible" in a["reason"] for a in actions)
    questions = runs.list_questions(world.conn, world.run_id)
    assert [q["question_key"] for q in questions] == [f"verify_blocked:{handoff_id}"]
    assert "could not run after 3 tries" in questions[0]["body"]
    world.drive(2)  # asking again adds nothing
    assert len(world.verify_actions()) == 3 and len(runs.list_questions(world.conn, world.run_id)) == 1


def test_a_verdict_for_another_probe_digest_is_not_accepted(world):
    world.start_attempt()
    (world.checkout / "feature.txt").write_text("x\n")
    handoff_id = world.request()["handoff_id"]
    ex = world.executor()
    for _ in range(5):  # commit, stamp, reserve the verification
        runs.run_step(world.conn)
        if world.verify_actions():
            break
        ex.poll_once()
        assert ex.wait_idle(30)
    ex.poll_once()  # the verification runs
    assert ex.wait_idle(30)
    with kb.write_txn(world.conn):  # the run's snapshot changed after the verification ran
        runs._insert_event(world.conn, world.run_id, snap.SNAPSHOT_EVENT,
                           {"path": str(world.shot.path), "digest": "0" * 64})
    runs.run_step(world.conn)
    assert world.row(handoff_id)["status"] == handoff.STAMPED
    unbound = [json.loads(e["payload"]) for e in runs.list_events(world.conn, world.run_id)
               if e["kind"] == "verify_unbound"]
    assert unbound == [{"handoff_id": handoff_id, "reason": "the verdict is for another probe digest"}]
    assert [a["status"] for a in world.verify_actions()] == ["accepted", "reserved"]  # a fresh round


# --------------------------------------------------------------------------
# The sealed container's command line (the real container: tests/integration)
# --------------------------------------------------------------------------

def test_the_sealed_container_carries_no_credential_and_mounts_only_the_clone(tmp_path, monkeypatch):
    board = tmp_path / "board" / "kanban.db"
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-a-real-key")
    monkeypatch.setenv("HERMES_KANBAN_DB", str(board))
    monkeypatch.setenv("DOCKER_HOST", "unix:///elsewhere.sock")
    clone = tmp_path / "verify" / "clone"
    config = rvc.VerifyContextConfig(image="verify-img", root=tmp_path / "verify",
                                     docker_host="unix:///configured.sock")
    box = rvc.SealedContainer(config, clone, label="rh_x")
    argv, env = box.argv("n1", "env", clone), box.client_env()
    flat = "\n".join(argv + [f"{k}={v}" for k, v in env.items()])
    assert "sk-test-not-a-real-key" not in flat and str(board) not in flat
    assert env["DOCKER_HOST"] == "unix:///configured.sock" and set(env) <= {"PATH", "HOME", "DOCKER_HOST"}
    mounts = [argv[i + 1] for i, a in enumerate(argv) if a == "-v"]
    assert mounts == [f"{clone}:{clone}", f"{clone}/.git:{clone}/.git:ro"]
    passed = {argv[i + 1].split("=", 1)[0] for i, a in enumerate(argv) if a == "-e"}
    assert passed == set(box.container_env())
    assert "--network=none" in argv and "--rm" in argv and "hermes-epic-runner=1" in argv
    assert argv[-5:] == ["--entrypoint", "bash", "verify-img", "-c", "env"]


def test_checkout_probes_read_both_shapes_and_skip_staging():
    rows = [{"issue_id": "a", "criteria": ["c1", {"text": "c2", "probe": {"command": "p2"}},
                                          {"text": "c3", "probe": {"runs_on": "staging", "command": "p3"}}],
             "probes": ["p1", {"command": "p4", "criterion": "named", "where": "observation"}]},
            {"issue_id": "b", "probes": ["other"]}]
    assert rv.checkout_probes(rows, "a") == [{"criterion": "c2", "command": "p2"},
                                             {"criterion": "c1", "command": "p1"}]
    assert rv.checkout_probes(rows, "zzz") == []
