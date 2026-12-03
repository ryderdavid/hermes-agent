"""Beads claims through the executor (hermes-agent-dkt.14, task 2.6).

Spec: beads-epic-runner design Decisions 1 and 4; requirement "Work starts from the right code
and the right owner", scenario "Someone else owns the issue".

Acceptance here: an issue claimed by another actor waits, with the owner named. Also: a run card
is admitted only after its claim is confirmed, the claim is an executor ``claim`` action under an
idempotent key, and after a restart an interrupted claim is found by issue ID, not claimed again.

Every Beads repository lives under pytest's tmp dir, with bd's ``HOME`` and ``TMPDIR`` pointed
there (bd refuses a board outside them). No real board is read or written.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from gateway import epic_run_beads_claims as gw_claims
from gateway.epic_run_executor import ActionKindRegistry, EpicRunExecutor, ObserverRegistry
from hermes_cli import beads_claims as bc
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_epic_run_beads_claims as claims
from hermes_cli import kanban_epic_runs as runs
from hermes_cli import kanban_run_admission as adm
from hermes_cli import kanban_run_cards as rc


def _find_bd():
    found = shutil.which("bd")
    if found:
        return found
    for candidate in ("/opt/homebrew/bin/bd", "/usr/local/bin/bd"):
        if os.access(candidate, os.X_OK):
            return candidate
    return None


BD = _find_bd()
pytestmark = pytest.mark.skipif(BD is None, reason="bd is not installed")
ACTOR = "epic-runner-actor"


class Sandbox:
    """A disposable HOME/TMPDIR holding one git repository with a Beads board."""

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
        self.bd("init", "--non-interactive", "--prefix", "clm", "--skip-agents", "--skip-hooks")

    def run(self, argv, cwd, check=True):
        proc = subprocess.run(argv, cwd=cwd, env={**os.environ, **self.env}, capture_output=True,
                              text=True, timeout=180, stdin=subprocess.DEVNULL, check=False)
        if check and proc.returncode != 0:
            raise AssertionError(f"{argv} failed: {proc.stderr or proc.stdout}")
        return proc

    def bd(self, *args, check=True):
        return self.run([BD, *args], self.repo, check=check)

    def create(self, title: str) -> str:
        return self.bd("create", title, "--silent").stdout.strip().splitlines()[-1]

    def assignee(self, issue_id: str):
        import json
        return json.loads(self.bd("show", issue_id, "--json").stdout)[0].get("assignee")


class Recorder:
    """A ``subprocess.run`` stand-in that records every bd argv."""

    def __init__(self):
        self.calls: list[list[str]] = []

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        return subprocess.run(argv, check=False, **kwargs)

    def claims(self, issue_id: str) -> int:
        return sum(1 for argv in self.calls if "--claim" in argv and issue_id in argv)


@pytest.fixture(scope="module")
def sandbox(tmp_path_factory):
    return Sandbox(tmp_path_factory.mktemp("beads-claims"))


# --------------------------------------------------------------------------
# The bd side
# --------------------------------------------------------------------------

def test_claim_then_reclaim_finds_the_existing_claim_by_id(sandbox):
    issue = sandbox.create("claim me")
    rec = Recorder()
    first = bc.claim_issue(str(sandbox.repo), issue, ACTOR, bd=BD, env=sandbox.env, runner=rec)
    assert first.outcome == "succeeded" and not first.found_existing
    assert sandbox.assignee(issue) == ACTOR and rec.claims(issue) == 1

    again = bc.claim_issue(str(sandbox.repo), issue, ACTOR, bd=BD, env=sandbox.env, runner=rec)
    assert again.outcome == "succeeded" and again.found_existing
    assert rec.claims(issue) == 1  # read by ID, not claimed again


def test_an_issue_held_by_another_actor_is_not_taken(sandbox):
    issue = sandbox.create("someone else's")
    sandbox.bd("update", issue, "--claim", "--actor", "alice")
    seen = bc.claim_issue(str(sandbox.repo), issue, ACTOR, bd=BD, env=sandbox.env)
    assert seen.outcome == "failed" and seen.owner == "alice"
    assert "claimed by alice" in seen.summary
    assert sandbox.assignee(issue) == "alice"


# --------------------------------------------------------------------------
# Through the run step, the executor and admission
# --------------------------------------------------------------------------

@pytest.fixture
def board(tmp_path, monkeypatch, all_assignees_spawnable):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    for var in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_DB", "HERMES_KANBAN_RUN_ID", "HERMES_KANBAN_BOARD"):
        monkeypatch.delenv(var, raising=False)
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    # Beads health is bead 2.3's concern: count every run's Beads as healthy here.
    monkeypatch.setattr(adm, "_DEFAULT_CHECKS_INSTALLED", True)
    monkeypatch.setattr(adm, "_CHECKS", {"beads_health": (adm.BEADS_UNAVAILABLE, lambda conn, member: None)})
    monkeypatch.setattr(claims, "_beads_ready", lambda conn, run_id: True)
    claims.install_admission_checks()
    claims.install()
    conn = kbc.connect()
    try:
        yield conn
    finally:
        conn.close()
        runs.unregister_run_phase(claims.PHASE_NAME)


def _executor(sandbox, runner=None):
    registry, observers = ActionKindRegistry(), ObserverRegistry()
    gw_claims.install(registry=registry, observers=observers, bd=BD, env=sandbox.env, runner=runner)
    return EpicRunExecutor(lambda: ["default"], registry=registry, observers=observers,
                           connect=lambda _board: kbc.connect())


def _run_card(conn, sandbox, issue):
    run_id = runs.create_run(conn, epic_id="clm-epic", repo=str(sandbox.repo),
                             terms={"beads": {"actor": ACTOR}})
    with kb.write_txn(conn):
        conn.execute("INSERT INTO epic_run_requirements (run_id, issue_id, title, created_at, updated_at) "
                     "VALUES (?, ?, ?, 1, 1)", (run_id, issue, issue))
    task_id = rc.create_run_card(conn, run_id=run_id, issue_id=issue, title=issue, assignee="alice")
    return run_id, task_id


def _tick(conn, spawned):
    kbd.dispatch_once(conn, spawn_fn=lambda task, workspace, board=None: spawned.append(task.id))


def _execute(executor):
    executor.poll_once()
    assert executor.wait_idle(timeout=120)


def _rejections(conn, task_id):
    import json
    return [json.loads(r[0]).get("admission") for r in conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'claim_rejected' ORDER BY id", (task_id,))]


def test_admitted_only_after_the_claim_is_confirmed(board, sandbox):
    conn = board
    issue = sandbox.create("ours to claim")
    run_id, task_id = _run_card(conn, sandbox, issue)
    executor = _executor(sandbox)
    spawned: list = []
    try:
        _tick(conn, spawned)  # the run step reserves the claim; admission refuses until it is confirmed
        assert spawned == [] and _rejections(conn, task_id) == ["claim_unconfirmed"]
        [claim] = [a for a in runs.list_actions(conn, run_id) if a["kind"] == "claim"]
        assert claim["action_key"] == claims.claim_key(issue, 1) and claim["expected_head"] is None
        assert sandbox.assignee(issue) is None  # nothing is claimed under the board lock

        _execute(executor)
        assert sandbox.assignee(issue) == ACTOR
        _tick(conn, spawned)
        assert spawned == [task_id]
        assert claims.claim_state(conn, run_id, issue)["state"] == "confirmed"
        # The idempotent key: the confirmed claim is one row, never reserved again.
        _tick(conn, spawned)
        assert [a["action_key"] for a in runs.list_actions(conn, run_id) if a["kind"] == "claim"] == [
            claims.claim_key(issue, 1)]
    finally:
        executor.shutdown(wait=True)


def test_an_issue_claimed_by_another_actor_waits_with_the_owner_named(board, sandbox, monkeypatch):
    conn = board
    issue = sandbox.create("claimed elsewhere")
    sandbox.bd("update", issue, "--claim", "--actor", "dana")
    run_id, task_id = _run_card(conn, sandbox, issue)
    executor = _executor(sandbox)
    spawned: list = []
    try:
        _tick(conn, spawned)
        _execute(executor)
        _tick(conn, spawned)
        assert spawned == []
        assert sandbox.assignee(issue) == "dana"  # the run never takes it
        state = claims.claim_state(conn, run_id, issue)
        assert state["state"] == "owned" and state["owner"] == "dana"

        status = adm.parallelism_status(conn, run_id)
        waiting = status["next_waiting"]
        assert waiting["issue_id"] == issue and waiting["reason"] == "owner_claim"
        assert "claimed by dana" in waiting["detail"]
        assert status["fault"] is False
        assert _rejections(conn, task_id)[-1] == "owner_claim"
        [event] = [e for e in runs.list_events(conn, run_id) if e["kind"] == "beads_claim"]
        assert '"owner":"dana"' in event["payload"] and '"claimed":false' in event["payload"]

        # Dana releases it; after the back-off the next round claims it and the card starts.
        sandbox.bd("update", issue, "--assignee", "", "--status", "open")
        later = runs._now() + claims.CLAIM_RETRY_SECONDS + 1
        monkeypatch.setattr(runs, "_now", lambda: later)
        _tick(conn, spawned)
        _execute(executor)
        _tick(conn, spawned)
        assert spawned == [task_id] and sandbox.assignee(issue) == ACTOR
        assert [a["action_key"] for a in runs.list_actions(conn, run_id) if a["kind"] == "claim"] == [
            claims.claim_key(issue, 1), claims.claim_key(issue, 2)]
    finally:
        executor.shutdown(wait=True)


def test_a_claim_interrupted_by_a_restart_is_found_by_issue_id(board, sandbox):
    conn = board
    issue = sandbox.create("interrupted claim")
    run_id, task_id = _run_card(conn, sandbox, issue)
    spawned: list = []
    _tick(conn, spawned)
    # A previous process claimed the action, ran the claim in Beads, and died before recording it.
    [row] = runs.claim_actions(conn, executor_id="exec-dead", kinds=["claim"])
    assert bc.claim_issue(str(sandbox.repo), issue, ACTOR, bd=BD, env=sandbox.env).claimed

    rec = Recorder()
    executor = _executor(sandbox, runner=rec)
    try:
        step = runs.run_step(conn, startup=True)  # the restart: the claim is held unknown
        assert row["id"] in step.unknown
        _execute(executor)  # the settle observation reads the issue by ID
        _tick(conn, spawned)
        assert claims.claim_state(conn, run_id, issue)["state"] == "confirmed"
        assert spawned == [task_id]
        assert rec.claims(issue) == 0 and any("show" in argv and issue in argv for argv in rec.calls)
        # Only the original claim action exists: nothing was reserved to claim it again.
        assert [a["action_key"] for a in runs.list_actions(conn, run_id) if a["kind"] == "claim"] == [
            claims.claim_key(issue, 1)]
    finally:
        executor.shutdown(wait=True)
