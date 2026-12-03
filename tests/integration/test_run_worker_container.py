"""Run-worker container boundary against real Docker (hermes-agent-dkt.13).

Drives the actual Hermes tool layer (``model_tools.handle_function_call``: terminal,
file tools, run handoff) under a run card's frozen terminal policy, with no model.
Marker files prove the boundary; the runner then commits and the handoff names it.

Opt-in: needs a Docker daemon and a folder the Docker VM shares with this host::

    HERMES_RUN_WORKER_DOCKER_ROOT=/Volumes/FileStore/tmp-run-worker \\
    HERMES_RUN_WORKER_DOCKER_IMAGE=hermes-run-worker:local \\
    DOCKER_HOST=unix://$HOME/.colima/default/docker.sock \\
    scripts/run_tests.sh -m integration tests/integration/test_run_worker_container.py

The image needs bash and git (any small Debian image with git installed works).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration

ROOT = os.environ.get("HERMES_RUN_WORKER_DOCKER_ROOT")
IMAGE = os.environ.get("HERMES_RUN_WORKER_DOCKER_IMAGE", "hermes-run-worker:local")


@pytest.fixture(autouse=True)
def _beads_healthy(monkeypatch):
    """These tests are not about Beads health: treat every run's Beads as healthy.
    (The real hook refuses a run card until its run has a healthy Beads check.)"""
    from hermes_cli import kanban_run_admission as _adm
    monkeypatch.setattr(_adm, "_DEFAULT_CHECKS_INSTALLED", True)
    monkeypatch.setitem(_adm._CHECKS, "beads_health", (_adm.BEADS_UNAVAILABLE, lambda conn, member: None))


def _docker_ok() -> bool:
    try:
        return subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True,
                              timeout=30, check=False).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


if not ROOT or not _docker_ok():
    pytest.skip("set HERMES_RUN_WORKER_DOCKER_ROOT (a folder shared with the Docker VM) and build "
                f"{IMAGE} to run the real-container boundary checks", allow_module_level=True)


@pytest.fixture
def world(monkeypatch):
    from tests.hermes_cli.test_kanban_run_worker import add_worktree, make_repo
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli import kanban_epic_runs as runs
    from hermes_cli import kanban_epic_snapshot as snap
    from hermes_cli import kanban_run_worker as rw

    base_dir = Path(ROOT) / f"rw-{uuid.uuid4().hex[:8]}"
    base_dir.mkdir(parents=True)
    home = base_dir / "hermes-home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    # Credentials the host process holds: none may reach the container.
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-a-real-key")
    monkeypatch.setenv("MY_SKILL_TOKEN", "ghp-test-not-a-real-token")
    kb.init_db()
    repo, base = make_repo(base_dir)
    checkout = add_worktree(repo, "t1", base)
    with kbc.connect_closing() as conn:
        run_id = runs.create_run(conn, epic_id="ep-1", base_sha=base, repo=str(repo))
        shot = snap.freeze_snapshot(conn, run_id, board_root=home, repo=repo,
                                    change_dir=repo / "openspec" / "changes" / "demo",
                                    visuals=["docs/mock.png"], check_paths=["scripts/check.sh"])
        task_id = kb.create_task(conn, title="ep-1.1", workspace_kind="worktree", workspace_path=str(checkout))
        with kb.write_txn(conn):
            conn.execute("INSERT INTO epic_run_requirements (run_id, issue_id, task_id, created_at, updated_at) "
                         "VALUES (?, 'ep-1.1', ?, 0, 0)", (run_id, task_id))
        claimed = kb.claim_task(conn, task_id)
        boundary = rw.prepare_boundary(conn, board_root=home, task_id=task_id, attempt=claimed.current_run_id,
                                       checkout=checkout, image=IMAGE)
    for key, value in rw.worker_env(boundary).items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("HERMES_KANBAN_DB", str(kb.kanban_db_path()))
    monkeypatch.setenv("HERMES_KANBAN_TASK", task_id)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", str(claimed.current_run_id))
    monkeypatch.setenv("HERMES_KANBAN_CLAIM_LOCK", claimed.claim_lock)
    # A skill-declared passthrough variable an ordinary Docker sandbox would forward.
    try:
        from tools.env_passthrough import register_env_passthrough
        register_env_passthrough(["MY_SKILL_TOKEN"])
    except Exception:
        pass
    (Path(boundary.web_cache) / "page.md").write_text("cached page\n")

    from tools.terminal_scope import reset_terminal_scope, set_terminal_scope
    token = set_terminal_scope(rw.terminal_scope(boundary))
    task_key = f"rw-test-{uuid.uuid4().hex[:8]}"
    try:
        yield {"boundary": boundary, "shot": shot, "home": home, "repo": repo, "checkout": checkout,
               "task_key": task_key, "snap": snap}
    finally:
        from tools.terminal_tool_lifecycle import cleanup_vm
        try:
            cleanup_vm(task_key)
        except Exception:
            pass
        reset_terminal_scope(token)
        subprocess.run(["chmod", "-R", "u+rwX", str(base_dir)], check=False)  # the sealed snapshot
        shutil.rmtree(base_dir, ignore_errors=True)


def _call(world, name, args):
    import model_tools
    return json.loads(model_tools.handle_function_call(name, args, task_id=world["task_key"]))


def _sh(world, command):
    out = _call(world, "terminal", {"command": command})
    return out.get("output", ""), out.get("exit_code")


def test_marker_files_untracked_spec_git_status_and_runner_commit(world):
    b, home, checkout, repo = world["boundary"], world["home"], world["checkout"], world["repo"]
    snapshot = Path(b.snapshot)

    # Inside the checkout: the write lands on the host.
    out, code = _sh(world, f"echo inside > {checkout}/marker-inside.txt && echo ok")
    assert code == 0, out
    assert (checkout / "marker-inside.txt").read_text() == "inside\n"

    # The board folder is not mounted: nothing the container writes reaches it.
    _sh(world, f"mkdir -p {home} && echo x > {home}/marker-board.txt; echo x > {home}/kanban.db")
    assert not (home / "marker-board.txt").exists()
    assert (home / "kanban.db").stat().st_size > 1  # still the real database

    # The snapshot is read-only, through the terminal and through the file tools.
    out, code = _sh(world, f"echo x > {snapshot}/marker-snapshot.txt")
    assert code != 0 and "Read-only file system" in out, out
    written = _call(world, "write_file", {"path": f"{snapshot}/openspec/demo/design.md", "content": "tampered"})
    assert "error" in json.dumps(written).lower(), written
    assert not (snapshot / "marker-snapshot.txt").exists()
    assert world["snap"].verify_snapshot(world["shot"])

    # Outside the checkout (the main working tree, the web cache, the Git metadata).
    _sh(world, f"echo x > {repo}/marker-outside.txt")
    assert not (repo / "marker-outside.txt").exists()
    out, code = _sh(world, f"echo x > {b.web_cache}/marker.txt")
    assert code != 0 and "Read-only file system" in out, out
    assert not (Path(b.web_cache) / "marker.txt").exists()
    out, code = _sh(world, f"echo x > {b.git_common_dir}/marker.txt")
    assert code != 0 and "Read-only file system" in out, out
    assert not (Path(b.git_common_dir) / "marker.txt").exists()

    # The untracked spec is readable from the snapshot, and the attempt's cached page too.
    read = _call(world, "read_file", {"path": f"{snapshot}/openspec/demo/design.md"})
    assert "# untracked design" in json.dumps(read), read
    out, code = _sh(world, f"cat {b.web_cache}/page.md")
    assert code == 0 and "cached page" in out

    # git status and git diff work in the container against the read-only metadata.
    (checkout / "scripts" / "check.sh").write_text("echo edited-by-worker\n")
    out, code = _sh(world, f"cd {checkout} && git status --porcelain && git diff --stat")
    assert code == 0, out
    assert "?? marker-inside.txt" in out and "scripts/check.sh" in out
    out, code = _sh(world, f"cd {checkout} && git -c user.name=w -c user.email=w@x commit -qam sneaky")
    assert code != 0, "workers must not be able to commit"

    # No credentials: neither the host's keys nor a passthrough variable, and no extra mounts.
    # Tool output redacts secret-looking values, so test presence, not the value.
    out, _ = _sh(world, 'for v in OPENAI_API_KEY MY_SKILL_TOKEN; do [ -n "${!v}" ] && echo "$v=SET"; done; echo done')
    assert "done" in out and "=SET" not in out, out
    from tools import terminal_tool
    container = next(env._container_id for key, env in terminal_tool._active_environments.items()
                     if world["task_key"] in key)
    mounts = json.loads(subprocess.run(["docker", "inspect", "--format", "{{json .Mounts}}", container],
                                       capture_output=True, text=True, check=True).stdout)
    binds = {(m["Source"], m["Destination"], m["RW"]) for m in mounts if m["Type"] == "bind"}
    assert binds == {(str(checkout), str(checkout), True), (b.git_common_dir, b.git_common_dir, False),
                     (b.snapshot, b.snapshot, False), (b.web_cache, b.web_cache, False)}, binds
    assert not [m for m in mounts if m["Type"] == "volume"], mounts

    # The run handoff, then the runner's commit after the worker is gone.
    saved = _call(world, "epic_run_handoff", {"summary": "marker work"})
    assert saved.get("ok"), saved
    from tools.terminal_tool_lifecycle import cleanup_vm
    cleanup_vm(world["task_key"])  # the worker exits
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli import kanban_run_handoff as run_handoff
    with kbc.connect_closing() as conn:
        request = run_handoff.get_handoff(conn, saved["handoff_id"])
    inputs = {"handoff_id": saved["handoff_id"], "boundary": json.loads(request["boundary"]),
              "message": "runner commit"}
    outcome, result, _ = run_handoff.commit_handoff(inputs)
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=checkout, capture_output=True, text=True,
                          env={**os.environ, "GIT_DIR": b.git_dir}, check=False).stdout.strip()
    assert outcome == "succeeded" and result["sha"] == head
    assert set(result["changed_paths"]) == {"marker-inside.txt", "scripts/check.sh"}
    assert run_handoff.commit_handoff(inputs)[1]["sha"] == head  # no second commit


def test_refused_tools_are_recorded(world):
    from hermes_cli import kanban_db_connect as kbc
    for name in ("delegate_task", "execute_code", "browser_exec"):
        result = _call(world, name, {})
        assert "not available to epic-run workers" in result.get("error", ""), result
    with kbc.connect_closing() as conn:
        tools = [json.loads(r[0])["tool"] for r in conn.execute(
            "SELECT payload FROM task_events WHERE kind='run_tool_refused'").fetchall()]
    assert tools == ["delegate_task", "execute_code", "browser_exec"]


def test_missing_shared_folder_fails_closed(world, monkeypatch):
    """A Docker VM that does not share a mounted folder must not hand the worker an empty one."""
    from hermes_cli import kanban_run_worker as rw
    from tools.terminal_scope import reset_terminal_scope, set_terminal_scope
    b = world["boundary"]
    scope = rw.terminal_scope(b)
    scope["TERMINAL_DOCKER_REQUIRED_PATHS"] = json.dumps([b.snapshot + "/does-not-exist"])
    token = set_terminal_scope(scope)
    key = world["task_key"] + "-missing"
    try:
        import model_tools
        out = json.loads(model_tools.handle_function_call("terminal", {"command": "echo hi"}, task_id=key))
        assert out.get("exit_code") != 0 and "not visible inside the container" in json.dumps(out), out
    finally:
        reset_terminal_scope(token)
