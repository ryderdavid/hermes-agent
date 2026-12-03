"""Run cards get the run-worker boundary; ordinary cards are unchanged (hermes-agent-dkt.13).

Spec: beads-epic-runner Decision 15 ("Each attempt gets a fresh container", "Only
allowlisted tools") and Decision 6 (run cards write to the board only through the
run handoff).
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_epic_runs as runs
from hermes_cli import kanban_epic_snapshot as snap
from tests.hermes_cli.test_kanban_run_worker import add_worktree, make_repo


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


def _claimed(conn, kanban_home, workspace):
    profile = kanban_home / "profiles" / "elias"
    profile.mkdir(parents=True, exist_ok=True)
    (profile / "config.yaml").write_text("{}\n")
    # A card model keeps build_policy off gateway.run's import-time update recovery (not under test).
    tid = kb.create_task(conn, title="t", assignee="elias", workspace_kind="dir", workspace_path=str(workspace),
                         model_override="m", provider_override="custom")
    task = kb.claim_task(conn, tid)
    assert task is not None
    return task, profile


def _build(task, profile, config):
    from gateway.session_contract import SessionActor
    from gateway.session_kanban import build_kanban_policy
    actor = SessionActor("owner", str(profile), frozenset({"session:create"}), "transport")
    connection = SimpleNamespace(authority=SimpleNamespace(profile_id=str(profile)), actor=actor, native_owner=True)
    params = {"board": "default", "task_id": task.id, "run_id": task.current_run_id,
              "claim_lock": task.claim_lock, "db": str(kb.kanban_db_path())}
    return build_kanban_policy(connection, params, config)[0]


CONFIG = {"model": {"default": "m", "provider": "custom"},
          "platform_toolsets": {"cli": ["terminal", "file", "browser", "delegation", "code_execution"]},
          "kanban": {"run_worker_image": "hermes-run-worker:local"}}


def test_ordinary_card_keeps_its_profile_terminal_and_toolsets(tmp_path, kanban_home):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    with kbc.connect_closing() as conn:
        task, profile = _claimed(conn, kanban_home, workspace)
    policy = _build(task, profile, CONFIG)
    assert "kanban" in policy.toolsets and "browser" in policy.toolsets
    assert json.loads(policy.terminal_json).get("TERMINAL_ENV", "local") == "local"
    assert "run_worker" not in json.loads(policy.kanban_json)


def test_run_card_is_pinned_to_the_run_worker_boundary(tmp_path, kanban_home):
    repo, base = make_repo(tmp_path)
    checkout = add_worktree(repo, "t1", base)
    with kbc.connect_closing() as conn:
        run_id = runs.create_run(conn, epic_id="ep-1", base_sha=base)
        shot = snap.freeze_snapshot(conn, run_id, board_root=kanban_home, repo=repo,
                                    change_dir=repo / "openspec" / "changes" / "demo")
        task, profile = _claimed(conn, kanban_home, checkout)
        with kb.write_txn(conn):
            conn.execute("INSERT INTO epic_run_requirements (run_id, issue_id, task_id, created_at, updated_at) "
                         "VALUES (?, 'ep-1.1', ?, 0, 0)", (run_id, task.id))
    try:
        policy = _build(task, profile, CONFIG)
        assert policy.toolsets == ("epic_run", "file", "terminal", "web")  # no kanban, browser, delegation
        terminal = json.loads(policy.terminal_json)
        assert terminal["TERMINAL_ENV"] == "docker"
        assert terminal["TERMINAL_DOCKER_SEALED"] == "true"
        assert terminal["TERMINAL_DOCKER_IMAGE"] == "hermes-run-worker:local"
        assert terminal["TERMINAL_CWD"] == policy.cwd == str(checkout)
        volumes = json.loads(terminal["TERMINAL_DOCKER_VOLUMES"])
        assert f"{shot.path}:{shot.path}:ro" in volumes
        assert not any(v.startswith(f"{kanban_home}:") for v in volumes)
        boundary = json.loads(policy.kanban_json)["run_worker"]
        assert boundary["run_id"] == run_id and boundary["attempt"] == task.current_run_id
        assert boundary["snapshot_digest"] == shot.digest
        # The frozen policy survives the owner's restore check.
        from dataclasses import asdict
        from gateway.session_policy import restore_policy
        assert restore_policy(asdict(policy)).toolsets == policy.toolsets
    finally:
        snap._unseal(shot.path)


def test_run_card_without_a_snapshot_is_refused(tmp_path, kanban_home):
    from hermes_state_runtime import RuntimeStoreError
    repo, base = make_repo(tmp_path)
    checkout = add_worktree(repo, "t1", base)
    with kbc.connect_closing() as conn:
        run_id = runs.create_run(conn, epic_id="ep-1", base_sha=base)
        task, profile = _claimed(conn, kanban_home, checkout)
        with kb.write_txn(conn):
            conn.execute("INSERT INTO epic_run_requirements (run_id, issue_id, task_id, created_at, updated_at) "
                         "VALUES (?, 'ep-1.1', ?, 0, 0)", (run_id, task.id))
    with pytest.raises(RuntimeStoreError, match="invalid_kanban_claim") as err:
        _build(task, profile, CONFIG)
    assert "snapshot" in (err.value.detail or "")
