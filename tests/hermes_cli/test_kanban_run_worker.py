"""Run snapshot, run-worker boundary and runner commit (hermes-agent-dkt.13).

Spec: beads-epic-runner, design Decisions 5, 6 and 15; requirements "Workers work
from a frozen snapshot behind a permission boundary", "Host-tools workers run in
a fresh container" and "The runner makes every candidate commit". The real
Docker checks live in tests/integration/test_run_worker_container.py.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_epic_runs as runs
from hermes_cli import kanban_epic_snapshot as snap
from hermes_cli import kanban_run_worker as rw


def _git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout


def make_repo(root: Path) -> tuple[Path, str]:
    """A repo whose check file changes after the base commit, plus an untracked OpenSpec change."""
    repo = root / "repo"
    (repo / "scripts").mkdir(parents=True)
    _git(repo.parent, "init", "-q", "-b", "main", str(repo))
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.invalid")
    (repo / "scripts" / "check.sh").write_text("echo base-check\n")
    (repo / "docs").mkdir()
    (repo / "docs" / "mock.png").write_bytes(b"\x89PNG-visual")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD").strip()
    (repo / "scripts" / "check.sh").write_text("echo changed-after-base\n")
    _git(repo, "commit", "-q", "-am", "later")
    change = repo / "openspec" / "changes" / "demo"
    (change / "specs").mkdir(parents=True)
    (change / "design.md").write_text("# untracked design\n")
    (change / "specs" / "spec.md").write_text("### Requirement: demo\n")
    return repo, base


def add_worktree(repo: Path, name: str, base: str) -> Path:
    target = repo / ".worktrees" / name
    _git(repo, "worktree", "add", "-q", "-b", f"wt/{name}", str(target), base)
    return target


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


@pytest.fixture
def conn(kanban_home):
    c = kbc.connect()
    try:
        yield c
    finally:
        c.close()


@pytest.fixture
def repo(tmp_path):
    return make_repo(tmp_path)


def _freeze(conn, kanban_home, repo, base, run_id=None):
    run_id = run_id or runs.create_run(conn, epic_id="ep-1", base_sha=base, repo=str(repo))
    shot = snap.freeze_snapshot(
        conn, run_id, board_root=kanban_home, repo=repo, change_dir=repo / "openspec" / "changes" / "demo",
        visuals=["docs/mock.png"], check_paths=["scripts/check.sh"], check_commands=["sh scripts/check.sh"],
        required_set=[{"issue_id": "ep-1.1", "criteria": ["it works"], "probes": ["sh scripts/check.sh"]}],
    )
    return run_id, shot


def _restore_writable(path: Path):
    if path.exists():
        snap._unseal(path)


# --------------------------------------------------------------------------
# Snapshot
# --------------------------------------------------------------------------

def test_snapshot_copies_untracked_spec_visuals_required_set_and_base_checks(conn, kanban_home, repo):
    repo, base = repo
    run_id, shot = _freeze(conn, kanban_home, repo, base)
    try:
        assert shot.path == kanban_home / "epic-runs" / run_id / "snapshot"
        # Untracked OpenSpec files are copied from disk.
        assert (shot.path / "openspec" / "demo" / "design.md").read_text() == "# untracked design\n"
        assert (shot.path / "openspec" / "demo" / "specs" / "spec.md").exists()
        assert (shot.path / "visuals" / "docs" / "mock.png").read_bytes() == b"\x89PNG-visual"
        # Check commands come from the base SHA, not the later working tree.
        assert (shot.path / "checks" / "scripts" / "check.sh").read_text() == "echo base-check\n"
        assert json.loads((shot.path / "checks" / "commands.json").read_text())["base_sha"] == base
        required = json.loads((shot.path / "required-set.json").read_text())
        assert required[0]["probes"] == ["sh scripts/check.sh"]
        # The digest is recorded on the run and validates.
        events = [e for e in runs.list_events(conn, run_id) if e["kind"] == snap.SNAPSHOT_EVENT]
        assert len(events) == 1 and json.loads(events[0]["payload"])["digest"] == shot.digest
        assert snap.get_snapshot(conn, run_id) == shot
        assert snap.verify_snapshot(shot)
    finally:
        _restore_writable(shot.path)


def test_snapshot_is_read_only_and_tampering_breaks_the_digest(conn, kanban_home, repo):
    repo, base = repo
    _run, shot = _freeze(conn, kanban_home, repo, base)
    try:
        design = shot.path / "openspec" / "demo" / "design.md"
        assert not os.stat(design).st_mode & stat.S_IWUSR
        assert not os.stat(shot.path).st_mode & stat.S_IWUSR
        snap._unseal(shot.path)
        design.write_text("tampered\n")
        assert not snap.verify_snapshot(shot)
        design.write_text("# untracked design\n")
        assert snap.verify_snapshot(shot)
        (shot.path / "extra.txt").write_text("added\n")
        assert not snap.verify_snapshot(shot)
    finally:
        _restore_writable(shot.path)


def test_snapshot_is_frozen_once_per_run(conn, kanban_home, repo):
    repo, base = repo
    run_id, first = _freeze(conn, kanban_home, repo, base)
    try:
        (repo / "openspec" / "changes" / "demo" / "design.md").write_text("edited after confirmation\n")
        again = snap.freeze_snapshot(conn, run_id, board_root=kanban_home, repo=repo,
                                     change_dir=repo / "openspec" / "changes" / "demo")
        assert again == first
        assert (first.path / "openspec" / "demo" / "design.md").read_text() == "# untracked design\n"
        assert len([e for e in runs.list_events(conn, run_id) if e["kind"] == snap.SNAPSHOT_EVENT]) == 1
    finally:
        _restore_writable(first.path)


def test_snapshot_refuses_a_check_file_missing_from_the_base(conn, kanban_home, repo):
    repo, base = repo
    run_id = runs.create_run(conn, epic_id="ep-1", base_sha=base)
    with pytest.raises(snap.SnapshotError, match="not in base"):
        snap.freeze_snapshot(conn, run_id, board_root=kanban_home, repo=repo,
                             change_dir=repo / "openspec" / "changes" / "demo", check_paths=["nope.sh"])
    assert snap.get_snapshot(conn, run_id) is None
    assert not snap.snapshot_dir(kanban_home, run_id).exists()


# --------------------------------------------------------------------------
# Boundary
# --------------------------------------------------------------------------

def _run_card(conn, kanban_home, repo, base):
    run_id, shot = _freeze(conn, kanban_home, repo, base)
    checkout = add_worktree(repo, "t1", base)
    task_id = kb.create_task(conn, title="ep-1.1", workspace_kind="worktree", workspace_path=str(checkout))
    with kb.write_txn(conn):
        conn.execute("INSERT INTO epic_run_requirements (run_id, issue_id, task_id, created_at, updated_at) "
                     "VALUES (?, 'ep-1.1', ?, 0, 0)", (run_id, task_id))
    return run_id, shot, checkout, task_id


def test_ordinary_cards_are_not_run_cards(conn):
    task_id = kb.create_task(conn, title="ordinary")
    assert rw.run_card(conn, task_id) is None


def test_boundary_records_paths_before_the_worker_and_pins_the_terminal(conn, kanban_home, repo):
    repo, base = repo
    _run_id, shot, checkout, task_id = _run_card(conn, kanban_home, repo, base)
    try:
        b = rw.prepare_boundary(conn, board_root=kanban_home, task_id=task_id, attempt=1,
                                checkout=checkout, image="img:test")
        assert b.git_common_dir == str((repo / ".git").resolve())
        assert b.git_dir == str((repo / ".git" / "worktrees" / "t1").resolve())
        assert Path(b.web_cache).is_dir() and Path(b.web_cache).parent == Path(b.attempt_dir)
        assert b.snapshot_digest == shot.digest
        scope = rw.terminal_scope(b, {"TERMINAL_TIMEOUT": "99", "TERMINAL_DOCKER_EXTRA_ARGS": '["-v", "/x:/x"]',
                                      "TERMINAL_DOCKER_FORWARD_ENV": '["GITHUB_TOKEN"]', "TERMINAL_ENV": "local"})
        assert scope["TERMINAL_ENV"] == "docker"
        assert scope["TERMINAL_TIMEOUT"] == "99"  # profile limits are kept
        assert scope["TERMINAL_DOCKER_EXTRA_ARGS"] == "[]"  # operator mounts are not
        assert scope["TERMINAL_DOCKER_FORWARD_ENV"] == "[]"
        assert scope["TERMINAL_DOCKER_SEALED"] == "true"
        assert scope["TERMINAL_CONTAINER_PERSISTENT"] == "false"
        assert scope["TERMINAL_DOCKER_PERSIST_ACROSS_PROCESSES"] == "false"
        volumes = json.loads(scope["TERMINAL_DOCKER_VOLUMES"])
        assert volumes[0] == f"{checkout}:{checkout}"
        assert f"{b.git_common_dir}:{b.git_common_dir}:ro" in volumes
        assert f"{b.snapshot}:{b.snapshot}:ro" in volumes
        assert f"{b.web_cache}:{b.web_cache}:ro" in volumes
        board_root = str(kanban_home)
        assert not any(v.split(":")[0] in (board_root, str(kanban_home / "kanban.db")) for v in volumes)
        assert len(volumes) == 4
    finally:
        _restore_writable(shot.path)


def test_beads_stays_out_of_the_run_worker_container(conn, kanban_home, repo, monkeypatch):
    """hermes-agent-dkt.56: the run handles Beads, so nothing of Beads reaches the worker's container:
    no bd binary or Beads folder is mounted and no Beads variable is passed, whatever the host has."""
    repo, base = repo
    monkeypatch.setenv("BEADS_DIR", str(repo / ".beads"))
    monkeypatch.setenv("BEADS_ACTOR", "someone")
    monkeypatch.setenv("BD_ACTOR", "someone")
    _run_id, shot, checkout, task_id = _run_card(conn, kanban_home, repo, base)
    try:
        b = rw.prepare_boundary(conn, board_root=kanban_home, task_id=task_id, attempt=1,
                                checkout=checkout, image="img:test")
        scope = rw.terminal_scope(b, {"TERMINAL_DOCKER_FORWARD_ENV": '["BEADS_DIR", "BD_ACTOR"]'})
        volumes = json.loads(scope["TERMINAL_DOCKER_VOLUMES"])
        assert not any(".beads" in v or v.split(":")[0].endswith("/bd") for v in volumes)
        assert scope["TERMINAL_DOCKER_FORWARD_ENV"] == "[]" and scope["TERMINAL_DOCKER_SEALED"] == "true"
        env = json.loads(scope["TERMINAL_DOCKER_ENV"])
        assert not any(k.startswith(("BEADS_", "BD_")) for k in env)
        assert not any(k.startswith(("BEADS_", "BD_")) for k in rw.worker_env(b))
    finally:
        _restore_writable(shot.path)


def test_boundary_carries_the_goals_never_list(conn, kanban_home, repo):
    """hermes-agent-dkt.7: the confirmed terms' never list reaches the worker's environment."""
    from tools.run_worker_denies import NEVER_ENV
    repo, base = repo
    run_id, shot, checkout, task_id = _run_card(conn, kanban_home, repo, base)
    try:
        with kb.write_txn(conn):
            conn.execute("UPDATE epic_runs SET terms = ? WHERE id = ?",
                         (json.dumps({"never": ["make release"]}), run_id))
        b = rw.prepare_boundary(conn, board_root=kanban_home, task_id=task_id, attempt=1,
                                checkout=checkout, image="img")
        assert b.never == ("make release",)
        assert json.loads(rw.worker_env(b)[NEVER_ENV]) == ["make release"]
    finally:
        _restore_writable(shot.path)


def test_boundary_fails_closed_without_a_valid_snapshot(conn, kanban_home, repo):
    repo, base = repo
    _run_id, shot, checkout, task_id = _run_card(conn, kanban_home, repo, base)
    snap._unseal(shot.path)
    try:
        (shot.path / "required-set.json").write_text("[]")
        with pytest.raises(rw.RunWorkerError, match="digest"):
            rw.prepare_boundary(conn, board_root=kanban_home, task_id=task_id, attempt=1,
                                checkout=checkout, image="img")
    finally:
        _restore_writable(shot.path)
    ordinary = kb.create_task(conn, title="ordinary")
    with pytest.raises(rw.RunWorkerError, match="not a card"):
        rw.prepare_boundary(conn, board_root=kanban_home, task_id=ordinary, attempt=1,
                            checkout=checkout, image="img")


def test_policy_for_a_run_card_pins_toolsets_and_terminal(conn, kanban_home, repo):
    from gateway.session_policy import LocalSessionPolicy
    repo, base = repo
    _run_id, shot, checkout, task_id = _run_card(conn, kanban_home, repo, base)
    try:
        b = rw.prepare_boundary(conn, board_root=kanban_home, task_id=task_id, attempt=1,
                                checkout=checkout, image="img")
        fields = set(LocalSessionPolicy.__dataclass_fields__)
        assert {"cwd", "toolsets", "terminal_json"} <= fields  # the fields this test fakes

        @dataclass(frozen=True)
        class FakePolicy:
            cwd: str
            toolsets: tuple
            terminal_json: str
        pinned = rw.apply_to_policy(FakePolicy(str(checkout), ("browser", "delegation", "terminal"),
                                               json.dumps({"TERMINAL_ENV": "local"})), b)
        assert pinned.toolsets == ("epic_run", "file", "terminal", "web")
        terminal = json.loads(pinned.terminal_json)
        assert terminal["TERMINAL_ENV"] == "docker" and terminal["TERMINAL_CWD"] == str(checkout)
    finally:
        _restore_writable(shot.path)


# --------------------------------------------------------------------------
# Runner commit
# --------------------------------------------------------------------------

@pytest.fixture
def boundary(conn, kanban_home, repo):
    repo, base = repo
    _run_id, shot, checkout, task_id = _run_card(conn, kanban_home, repo, base)
    b = rw.prepare_boundary(conn, board_root=kanban_home, task_id=task_id, attempt=1,
                            checkout=checkout, image="img")
    yield b
    _restore_writable(shot.path)


def _count(checkout):
    return int(_git(checkout, "rev-list", "--count", "HEAD").strip())


def test_runner_commit_commits_the_checkout_once(boundary):
    checkout = Path(boundary.checkout)
    (checkout / "new.txt").write_text("worker output\n")
    (checkout / "scripts" / "check.sh").write_text("echo edited\n")
    before = _count(checkout)
    first = rw.runner_commit(boundary, handoff_id="rh_1", message="t1: handoff")
    assert first.created and _count(checkout) == before + 1
    assert first.sha == _git(checkout, "rev-parse", "HEAD").strip()
    assert set(first.changed_paths) == {"new.txt", "scripts/check.sh"}
    assert "Hermes-Run-Handoff: rh_1" in _git(checkout, "log", "-1", "--format=%B")
    assert _git(checkout, "status", "--porcelain") == ""
    # Same checkout state and the recorded SHA: no second commit.
    again = rw.runner_commit(boundary, handoff_id="rh_1", message="t1: handoff", recorded_sha=first.sha)
    assert again.sha == first.sha and not again.created and _count(checkout) == before + 1
    # A restart after the commit but before the SHA was recorded: the trailer finds it.
    recovered = rw.runner_commit(boundary, handoff_id="rh_1", message="t1: handoff")
    assert recovered.sha == first.sha and not recovered.created and _count(checkout) == before + 1


def test_runner_commit_refuses_a_recorded_sha_that_is_not_head(boundary):
    with pytest.raises(rw.RunWorkerError, match="not the checkout's HEAD"):
        rw.runner_commit(boundary, handoff_id="rh_1", message="m", recorded_sha="0" * 40)


def test_runner_commit_ignores_a_rewritten_git_file_and_runs_no_hooks(boundary, tmp_path):
    """The worker can rewrite the checkout's ``.git`` file; the runner uses the Git dir recorded
    before the worker ran and runs no checkout-controlled hooks on the host."""
    checkout = Path(boundary.checkout)
    evil = checkout / "evil.git"  # a Git dir the worker planted inside its checkout
    _git(checkout, "init", "-q", "--bare", str(evil))
    hook_marker = tmp_path / "hook-ran"
    (evil / "hooks" / "pre-commit").write_text(f"#!/bin/sh\ntouch {hook_marker}\n")
    os.chmod(evil / "hooks" / "pre-commit", 0o755)
    (checkout / ".git").write_text(f"gitdir: {evil}\n")
    (checkout / "work.txt").write_text("x\n")
    commit = rw.runner_commit(boundary, handoff_id="rh_2", message="m")
    assert commit.created and not hook_marker.exists()
    log = subprocess.run(["git", "log", "-1", "--format=%H"], cwd=boundary.checkout, capture_output=True,
                         text=True, env={**os.environ, "GIT_DIR": boundary.git_dir}, check=False).stdout.strip()
    assert log == commit.sha


def test_runner_commit_refuses_a_nested_repository(boundary):
    """A nested Git repository would be committed as a gitlink: the runner refuses it and leaves
    the index as it was (the run handoff turns this into a rejected handoff)."""
    checkout = Path(boundary.checkout)
    nested = checkout / "vendor" / "lib"
    nested.mkdir(parents=True)
    _git(nested.parent, "init", "-q", str(nested))
    _git(nested, "-c", "user.name=t", "-c", "user.email=t@x", "commit", "-q", "--allow-empty", "-m", "inner")
    (checkout / "ok.txt").write_text("fine\n")
    before = _count(checkout)
    with pytest.raises(rw.NestedRepositoryError, match="vendor/lib"):
        rw.runner_commit(boundary, handoff_id="rh_3", message="m")
    assert _count(checkout) == before
    assert _git(checkout, "diff", "--cached", "--name-only") == ""


def test_worker_env_carries_the_recorded_boundary(boundary):
    env = rw.worker_env(boundary)
    assert rw.RunWorkerBoundary.from_dict(json.loads(env["HERMES_EPIC_RUN_BOUNDARY"])) == boundary
