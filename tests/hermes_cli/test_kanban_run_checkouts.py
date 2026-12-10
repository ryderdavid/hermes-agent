"""Run-card checkouts: preserved after a failed attempt, fresh for a retry (hermes-agent-dkt.7),
made in the repository's ``.worktrees`` folder (OpenSpec in-repo-worktrees, milestone 2; they were
under the run artifacts root, hermes-agent-dkt.40, and a checkout recorded there is still reused).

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


def _checkout_dir(conn, task_id, number, repo):
    """``<repo>/.worktrees/run-<run>-<task>-attempt-<n>``, ``<n>`` the card's own attempt number
    (hermes-agent-dkt.54)."""
    run_id = rc.run_membership(conn, task_id)["run_id"]
    return Path(repo) / ".worktrees" / f"run-{run_id}-{task_id}-attempt-{number}"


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
    assert first == _checkout_dir(conn, task_id, 1, repo)
    assert attempt1.workspace_path == str(first) and attempt1.branch_name == f"wt/{task_id}-attempt-1"
    assert _git(first, "rev-parse", "HEAD") == base  # started at the run's head, not main's HEAD
    (first / "README.md").write_text("half-done edit\n")
    (first / "scratch.txt").write_text("untracked\n")

    _fail_attempt(conn, task_id)
    second = _dispatch(conn)
    attempt2 = kb.get_task(conn, task_id)
    assert second != first and second == _checkout_dir(conn, task_id, 2, repo)
    assert attempt2.workspace_path == str(second)
    assert (second / "README.md").read_text() == "base\n" and not (second / "scratch.txt").exists()
    assert _git(second, "status", "--porcelain") == ""
    # The failed attempt's checkout is untouched.
    assert (first / "README.md").read_text() == "half-done edit\n" and (first / "scratch.txt").exists()


def test_checkouts_go_in_the_repository_not_the_run_artifacts_root(conn, repo, tmp_path, monkeypatch):
    """OpenSpec in-repo-worktrees milestone 2: the checkout is a Hermes worktree like any other;
    the run artifacts root keeps only snapshots and attempt folders. The main tree stays clean:
    ``.worktrees/`` is excluded through ``info/exclude``, not a tracked ``.gitignore`` edit."""
    from hermes_cli import config as hermes_config
    repo, base = repo
    shared = tmp_path / "shared-with-the-vm"
    monkeypatch.setattr(hermes_config, "load_config_readonly",
                        lambda: {"kanban": {"run_worker": {"run_artifacts_root": str(shared)}}})
    task_id = _run_card(conn, repo, base)
    checkout = _dispatch(conn)
    assert checkout == _checkout_dir(conn, task_id, 1, repo)
    assert not checkout.is_relative_to(shared)
    assert _git(checkout, "rev-parse", "HEAD") == base
    assert str(checkout) in _git(repo, "worktree", "list")
    assert _git(repo, "status", "--porcelain") == ""
    assert not (repo / ".gitignore").exists()


def test_a_retried_spawn_reuses_a_checkout_recorded_at_the_old_location(conn, repo, tmp_path):
    """Attempts started before the move keep their checkout under the run artifacts root."""
    from hermes_cli import kanban_run_checkouts as krc
    repo, base = repo
    task_id = _run_card(conn, repo, base)
    assert kb.claim_task(conn, task_id) is not None
    task = kb.get_task(conn, task_id)
    folder, branch = krc.attempt_names(task_id, 1)
    old = tmp_path / ".hermes" / "epic-runs" / "run" / "checkouts" / folder
    old.parent.mkdir(parents=True)
    _git(repo, "worktree", "add", "-b", branch, str(old), base)
    krc._record_checkout(conn, task_id, int(task.current_run_id), 1, old.resolve(), branch, base, [])
    checkout, got_branch = krc.attempt_checkout(conn, task)
    assert (checkout, got_branch) == (old.resolve(), branch)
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


# --- Expected base (hermes-agent-dkt.14, task 2.6) -------------------------------------------
# Spec: beads-epic-runner Decision 4; requirement "Work starts from the right code and the right
# owner", scenario "A dependent issue starts".

def _dependent_run(conn, repo, base):
    """Issues A and B of one run; B's card depends on A's."""
    run_id = runs.create_run(conn, epic_id="bd-epic", base_sha=base, repo=str(repo))
    with kb.write_txn(conn):
        for issue in ("bd-A", "bd-B"):
            conn.execute("INSERT INTO epic_run_requirements (run_id, issue_id, title, created_at, updated_at) "
                         "VALUES (?, ?, ?, 1, 1)", (run_id, issue, issue))
    a = rc.create_run_card(conn, run_id=run_id, issue_id="bd-A", title="A", assignee="elias",
                           workspace_kind="worktree", workspace_path=str(repo))
    b = rc.create_run_card(conn, run_id=run_id, issue_id="bd-B", title="B", assignee="elias",
                           workspace_kind="worktree", workspace_path=str(repo), parents=[a])
    return run_id, a, b


def _integrate(conn, run_id, task_id, checkout, filename):
    """Stand-in for bead 4.2: commit the card's work, record it integrated, release dependants."""
    (checkout / filename).write_text("prerequisite work\n")
    _git(checkout, "add", filename)
    _git(checkout, "commit", "-m", f"integrate {filename}")
    sha = _git(checkout, "rev-parse", "HEAD")
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status = 'done', claim_lock = NULL, current_run_id = NULL WHERE id = ?",
                     (task_id,))
        conn.execute("UPDATE epic_run_requirements SET status = 'integrated', integrated_sha = ? "
                     "WHERE run_id = ? AND task_id = ?", (sha, run_id, task_id))
    kb.recompute_ready(conn)
    return sha


def test_a_dependent_issues_checkout_contains_its_integrated_prerequisite(conn, repo, monkeypatch):
    repo, base = repo
    monkeypatch.setattr(kb, "_resolve_rate_limit_cooldown_seconds", lambda: 0)
    run_id, a, b = _dependent_run(conn, repo, base)
    a_checkout = _dispatch(conn)
    assert kb.get_task(conn, b).status == "todo"
    integrated = _integrate(conn, run_id, a, a_checkout, "a.txt")

    # The integration head has not moved yet: B's checkout would miss A, so B waits, uncharged
    # (bead 4.2 holds B in todo until the run's head contains A's integration).
    spawned = []
    kbd.dispatch_once(conn, spawn_fn=lambda task, workspace, board=None: spawned.append(workspace) or 1)
    assert spawned == []
    card = kb.get_task(conn, b)
    assert card.status == "todo" and card.consecutive_failures == 0
    from hermes_cli.kanban_run_release import unmet_for_task
    assert "does not contain bd-A's integration" in unmet_for_task(conn, b)[0]
    # The checkout's own check reads real Git ancestry against that head, and refuses too.
    from hermes_cli import kanban_run_checkouts as rco
    with pytest.raises(rco.CheckoutNotReady, match="does not contain integrated prerequisite bd-A"):
        rco._check_prerequisites(repo, base, rco.prerequisites(conn, b, run_id))

    # The head moves to include A: B becomes ready, and its fresh checkout starts there, read at spawn.
    runs.set_expected_head(conn, run_id, integrated)
    kb.recompute_ready(conn)
    assert kb.get_task(conn, b).status == "ready"
    b_checkout = _dispatch(conn)
    head = _git(b_checkout, "rev-parse", "HEAD")
    assert head == integrated
    subprocess.run(["git", "-C", str(b_checkout), "merge-base", "--is-ancestor", integrated, head], check=True)
    assert (b_checkout / "a.txt").read_text() == "prerequisite work\n"
    event = conn.execute("SELECT payload FROM task_events WHERE task_id = ? AND kind = 'run_checkout' "
                         "ORDER BY id DESC LIMIT 1", (b,)).fetchone()
    assert integrated in event["payload"] and '"bd-A"' in event["payload"]


def test_checkout_is_verified_against_its_expected_base_before_the_first_write(conn, repo):
    repo, base = repo
    task_id = _run_card(conn, repo, base)
    # A stale branch of the attempt's name, left pointing at another commit.
    _git(repo, "branch", f"wt/{task_id}-attempt-1", "main")
    spawned = []
    kbd.dispatch_once(conn, spawn_fn=lambda task, workspace, board=None: spawned.append(workspace) or 1)
    assert spawned == []
    assert "not its expected base" in (kb.get_task(conn, task_id).last_failure_error or "")


def test_checkout_names_use_the_cards_own_attempt_number(conn, repo):
    """The board has run other cards first, so the board-wide attempt id is not 1; the card's first
    checkout is still attempt 1, and the run_checkout event keeps the board-wide id beside it
    (hermes-agent-dkt.54)."""
    repo, base = repo
    other = kb.create_task(conn, title="earlier work", assignee="elias")
    for _ in range(2):  # two earlier attempts elsewhere on the board
        assert kb.claim_task(conn, other) is not None
        with kb.write_txn(conn):
            kb._end_run(conn, other, outcome="crashed", status="crashed")
            conn.execute("UPDATE tasks SET status = 'ready', claim_lock = NULL, current_run_id = NULL WHERE id = ?",
                         (other,))
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status = 'done' WHERE id = ?", (other,))
    task_id = _run_card(conn, repo, base)
    checkout = _dispatch(conn)
    task = kb.get_task(conn, task_id)
    assert task.current_run_id > 1
    assert checkout == _checkout_dir(conn, task_id, 1, repo) and task.branch_name == f"wt/{task_id}-attempt-1"
    (event,) = conn.execute("SELECT payload FROM task_events WHERE task_id = ? AND kind = 'run_checkout'",
                            (task_id,)).fetchall()
    payload = __import__("json").loads(event["payload"])
    assert (payload["attempt"], payload["card_attempt"]) == (task.current_run_id, 1)
