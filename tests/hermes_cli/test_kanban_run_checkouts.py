"""Run-card checkouts: preserved after a failed attempt, fresh for a retry (hermes-agent-dkt.7),
made under the run artifacts root with everything else the run-worker container binds
(hermes-agent-dkt.40).

Spec: beads-epic-runner Durability Decision 5; kanban-unattended-durability requirement
"Workers cannot run destructive or publishing commands" ("A failed checkout SHALL be preserved,
and a retry SHALL use a fresh checkout"). An ordinary worktree card is the control: it keeps one
worktree across attempts, and completion/archive cleanup still removes a clean one.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_epic_runs as runs
from hermes_cli import kanban_run_cards as rc
from hermes_cli.kanban_attempt import AttemptBinding


@pytest.fixture(autouse=True)
def _beads_healthy(monkeypatch):
    """These tests are not about Beads health: treat every run's Beads as healthy.
    (The real hook refuses a run card until its run has a healthy Beads check.)"""
    from hermes_cli import kanban_run_admission as _adm
    monkeypatch.setattr(_adm, "_DEFAULT_CHECKS_INSTALLED", True)
    monkeypatch.setitem(_adm._CHECKS, "beads_health", (_adm.BEADS_UNAVAILABLE, lambda conn, member: None))


def _git(repo, *args):
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "T")
    (repo / "README.md").write_text("base\n")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD")
    (repo / "README.md").write_text("main moved on\n")  # the main tree's HEAD is not the run base
    _git(repo, "commit", "-am", "later")
    return repo.resolve(), base


@pytest.fixture
def conn(tmp_path, monkeypatch, all_assignees_spawnable):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    c = kbc.connect()
    try:
        yield c
    finally:
        c.close()


def _run_card(conn, repo, base):
    run_id = runs.create_run(conn, epic_id="bd-epic", base_sha=base, repo=str(repo))
    with kb.write_txn(conn):
        conn.execute("INSERT INTO epic_run_requirements (run_id, issue_id, title, created_at, updated_at) "
                     "VALUES (?, 'bd-1', 'issue', 1, 1)", (run_id,))
    return rc.create_run_card(conn, run_id=run_id, issue_id="bd-1", title="bd-1", assignee="elias",
                              workspace_kind="worktree", workspace_path=str(repo))


def _dispatch(conn):
    spawned = []
    kbd.dispatch_once(conn, spawn_fn=lambda task, workspace, board=None: spawned.append(workspace) or 4242)
    assert len(spawned) == 1, spawned
    return Path(spawned[0])


def _checkout_dir(conn, task_id, attempt, root=None):
    """``<run artifacts root>/epic-runs/<run>/checkouts/<task>-r<attempt>``; the root defaults to
    the board's folder."""
    from hermes_cli.kanban_db_connect import _main_db_file
    run_id = rc.run_membership(conn, task_id)["run_id"]
    root = Path(root) if root else Path(_main_db_file(conn)).resolve().parent
    return root / "epic-runs" / run_id / "checkouts" / f"{task_id}-r{attempt}"


def _fail_attempt(conn, task_id):
    task = kb.get_task(conn, task_id)
    kbd._record_task_failure(conn, task_id, "worker crashed", outcome="crashed", release_claim=True,
                             end_run=True, failure_limit=10,
                             attempt=AttemptBinding(int(task.current_run_id), task.claim_lock))
    assert kb.get_task(conn, task_id).status == "ready"


def test_retry_gets_a_fresh_checkout_and_the_failed_one_is_preserved(conn, repo):
    repo, base = repo
    task_id = _run_card(conn, repo, base)
    first = _dispatch(conn)
    attempt1 = kb.get_task(conn, task_id)
    assert first == _checkout_dir(conn, task_id, attempt1.current_run_id)
    assert attempt1.workspace_path == str(first) and attempt1.branch_name == f"wt/{task_id}-r{attempt1.current_run_id}"
    assert _git(first, "rev-parse", "HEAD") == base  # started at the run's head, not main's HEAD
    (first / "README.md").write_text("half-done edit\n")
    (first / "scratch.txt").write_text("untracked\n")

    _fail_attempt(conn, task_id)
    second = _dispatch(conn)
    attempt2 = kb.get_task(conn, task_id)
    assert second != first and second == _checkout_dir(conn, task_id, attempt2.current_run_id)
    assert attempt2.workspace_path == str(second)
    assert (second / "README.md").read_text() == "base\n" and not (second / "scratch.txt").exists()
    assert _git(second, "status", "--porcelain") == ""
    # The failed attempt's checkout is untouched.
    assert (first / "README.md").read_text() == "half-done edit\n" and (first / "scratch.txt").exists()


def test_checkouts_go_under_the_configured_run_artifacts_root(conn, repo, tmp_path, monkeypatch):
    from hermes_cli import config as hermes_config
    repo, base = repo
    shared = tmp_path / "shared-with-the-vm"
    monkeypatch.setattr(hermes_config, "load_config_readonly",
                        lambda: {"kanban": {"run_worker": {"run_artifacts_root": str(shared)}}})
    task_id = _run_card(conn, repo, base)
    checkout = _dispatch(conn)
    attempt = kb.get_task(conn, task_id)
    assert checkout == _checkout_dir(conn, task_id, attempt.current_run_id, root=shared)
    assert _git(checkout, "rev-parse", "HEAD") == base
    assert str(checkout) in _git(repo, "worktree", "list")
    assert not (repo / ".worktrees").exists()


def test_a_run_cards_checkout_survives_workspace_cleanup(conn, repo):
    repo, base = repo
    task_id = _run_card(conn, repo, base)
    checkout = _dispatch(conn)
    assert _git(checkout, "status", "--porcelain") == ""  # clean: ordinary cleanup would remove it
    assert kb.archive_task(conn, task_id)
    assert checkout.is_dir() and str(checkout) in _git(repo, "worktree", "list")


def test_unknown_run_head_fails_the_spawn_closed(conn, repo):
    repo, _base = repo
    task_id = _run_card(conn, repo, "0" * 40)
    spawned = []
    kbd.dispatch_once(conn, spawn_fn=lambda task, workspace, board=None: spawned.append(workspace) or 1)
    assert spawned == []
    assert "is not a commit" in (kb.get_task(conn, task_id).last_failure_error or "")


def test_ordinary_worktree_card_control(conn, repo):
    repo, _base = repo
    task_id = kb.create_task(conn, title="ordinary", assignee="elias", workspace_kind="worktree",
                             workspace_path=str(repo))
    first = _dispatch(conn)
    assert first == repo / ".worktrees" / task_id  # unchanged naming
    _fail_attempt(conn, task_id)
    assert _dispatch(conn) == first  # the retry reuses the same worktree, as before
    _fail_attempt(conn, task_id)
    assert kb.archive_task(conn, task_id)
    assert not first.exists()  # clean ordinary worktrees are still removed
