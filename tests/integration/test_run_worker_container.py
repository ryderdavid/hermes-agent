"""Run-worker container boundary against real Docker (hermes-agent-dkt.13, hermes-agent-dkt.40).

Drives the actual Hermes tool layer (``model_tools.handle_function_call``: terminal,
file tools, run handoff) under a run card's frozen terminal policy, with no model.
Marker files prove the boundary; the runner then commits and the handoff names it.

Opt-in. Every sandbox value comes from a config file with a ``kanban.run_worker`` section, the
same shape as ``~/.hermes/config.yaml`` (``docker_host`` or ``docker_context``, ``image`` and
``run_artifacts_root`` must be set; nothing falls back to a default)::

    HERMES_RUN_WORKER_TEST_CONFIG=/path/to/run-worker-test.yaml \\
    scripts/run_tests.sh -m integration tests/integration/test_run_worker_container.py

``run_artifacts_root`` must be a folder the Docker VM shares: the test puts its board, repository,
snapshot, attempt folder and checkout there. Build the image with ``hermes kanban run-worker setup``
(or ``scripts/build-run-worker-image.sh``).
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

CONFIG_FILE = os.environ.get("HERMES_RUN_WORKER_TEST_CONFIG")


def _load_config() -> dict:
    import yaml
    return yaml.safe_load(Path(CONFIG_FILE).read_text(encoding="utf-8-sig")) or {}


def _sandbox():
    from hermes_cli.kanban_run_worker_sandbox import load_sandbox
    return load_sandbox(_load_config())


def _docker(*args: str) -> list[str]:
    """The docker CLI pointed at the configured daemon, never the environment's."""
    return ["docker", *SANDBOX.docker_args(), *args]


def _skip_reason():
    if not CONFIG_FILE:
        return "set HERMES_RUN_WORKER_TEST_CONFIG to a config file with a kanban.run_worker section"
    sandbox = _sandbox()
    missing = [key for key, value in (("docker_host or docker_context", sandbox.docker_args()),
                                      ("image", sandbox.image), ("run_artifacts_root", sandbox.run_artifacts_root))
               if not value]
    if missing:
        return f"kanban.run_worker in {CONFIG_FILE} must set {', '.join(missing)}"
    try:
        found = subprocess.run(["docker", *sandbox.docker_args(), "image", "inspect", sandbox.image],
                               capture_output=True, timeout=30, check=False).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        found = False
    return None if found else f"build {sandbox.image} on {sandbox.docker_args()} (hermes kanban run-worker setup)"


if (_reason := _skip_reason()) is not None:
    pytest.skip(_reason, allow_module_level=True)
SANDBOX = _sandbox()
CONFIG = _load_config()


@pytest.fixture
def world(monkeypatch):
    # Not about Beads health: admission treats this run's Beads as healthy (as the unit tests do).
    from hermes_cli import kanban_run_admission as _adm
    monkeypatch.setattr(_adm, "_DEFAULT_CHECKS_INSTALLED", True)
    monkeypatch.setitem(_adm._CHECKS, "beads_health", (_adm.BEADS_UNAVAILABLE, lambda conn, member: None))
    from dataclasses import replace
    from tests.hermes_cli.test_kanban_run_worker import make_repo
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli import kanban_epic_runs as runs
    from hermes_cli import kanban_epic_snapshot as snap
    from hermes_cli import kanban_run_worker as rw
    from hermes_cli import kanban_run_worker_sandbox as sb
    from hermes_cli.kanban_run_checkouts import attempt_checkout

    # One folder per test inside the configured run artifacts root.
    base_dir = Path(SANDBOX.run_artifacts_root) / f"rw-{uuid.uuid4().hex[:8]}"
    base_dir.mkdir(parents=True)
    artifacts = sb.artifacts_root(replace(SANDBOX, run_artifacts_root=str(base_dir / "artifacts")), "/unused")
    home = base_dir / "hermes-home"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    # Credentials the host process holds: none may reach the container.
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-a-real-key")
    monkeypatch.setenv("MY_SKILL_TOKEN", "ghp-test-not-a-real-token")
    kb.init_db()
    repo, base = make_repo(base_dir)
    with kbc.connect_closing() as conn:
        run_id = runs.create_run(conn, epic_id="ep-1", base_sha=base, repo=str(repo))
        shot = snap.freeze_snapshot(conn, run_id, board_root=artifacts, repo=repo,
                                    change_dir=repo / "openspec" / "changes" / "demo",
                                    visuals=["docs/mock.png"], check_paths=["scripts/check.sh"])
        task_id = kb.create_task(conn, title="ep-1.1", workspace_kind="worktree", workspace_path=str(repo))
        with kb.write_txn(conn):
            conn.execute("INSERT INTO epic_run_requirements (run_id, issue_id, task_id, created_at, updated_at) "
                         "VALUES (?, 'ep-1.1', ?, 0, 0)", (run_id, task_id))
        claimed = kb.claim_task(conn, task_id)
        checkout, _branch = attempt_checkout(conn, claimed, artifacts_root=artifacts)
        boundary = rw.prepare_boundary(conn, board_root=artifacts, task_id=task_id,
                                       attempt=claimed.current_run_id, checkout=checkout, image="")
        boundary = rw.with_sandbox(boundary, CONFIG, {})
    # Everything the container binds, except the repository's Git metadata, is under the root.
    for path in (boundary.checkout, boundary.snapshot, boundary.web_cache, boundary.attempt_dir):
        assert Path(path).is_relative_to(artifacts), path
    assert boundary.image == SANDBOX.image and SANDBOX.docker_args()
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
    mounts = json.loads(subprocess.run(_docker("inspect", "--format", "{{json .Mounts}}", container),
                                       capture_output=True, text=True, check=True).stdout)
    binds = {(m["Source"], m["Destination"], m["RW"]) for m in mounts if m["Type"] == "bind"}
    assert binds == {(str(checkout), str(checkout), True), (b.git_common_dir, b.git_common_dir, False),
                     (b.snapshot, b.snapshot, False), (b.web_cache, b.web_cache, False)}, binds
    assert not [m for m in mounts if m["Type"] == "volume"], mounts
    # The container runs on the configured daemon and carries the runner's label.
    labels = json.loads(subprocess.run(_docker("inspect", "--format", "{{json .Config.Labels}}", container),
                                       capture_output=True, text=True, check=True).stdout)
    assert labels.get("hermes-epic-runner") == "1", labels

    # The run handoff, then the runner's commit after the worker is gone.
    saved = _call(world, "epic_run_handoff", {"summary": "marker work"})
    assert saved.get("ok"), saved
    from tools.terminal_tool_lifecycle import cleanup_vm
    cleanup_vm(world["task_key"])  # the worker exits
    _wait_gone(container)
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


def _wait_gone(container: str) -> None:
    """The worker's teardown removes exactly its own container."""
    import time
    from tools.environments.docker import DockerEnvironment
    DockerEnvironment.wait_for_all_teardowns(timeout=30)
    for _ in range(30):
        left = subprocess.run(_docker("ps", "-a", "-q", "--filter", f"id={container}"),
                              capture_output=True, text=True, check=True).stdout.strip()
        if not left:
            return
        time.sleep(1)
    raise AssertionError(f"container {container[:12]} was not removed")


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
    from hermes_cli.kanban_run_worker_sandbox import artifacts_hint
    scope["TERMINAL_DOCKER_REQUIRED_PATHS"] = json.dumps([{"path": b.snapshot + "/does-not-exist",
                                                           "hint": artifacts_hint()}])
    token = set_terminal_scope(scope)
    key = world["task_key"] + "-missing"
    try:
        import model_tools
        out = json.loads(model_tools.handle_function_call("terminal", {"command": "echo hi"}, task_id=key))
        assert out.get("exit_code") != 0 and "not visible inside the container" in json.dumps(out), out
        assert "kanban.run_worker.run_artifacts_root" in json.dumps(out), out  # names the key to change
    finally:
        reset_terminal_scope(token)
