"""The run-worker sandbox comes from ``kanban.run_worker`` config (hermes-agent-dkt.40).

Nothing about the sandbox is hard-coded: the Docker daemon, the image, the run artifacts root
and the VM mounts are read from config, with defaults that are safe for anyone. The boundary
carries the daemon and the ``hermes-epic-runner=1`` label into the worker's terminal policy, and
every path the container must see names the config key to change when the VM cannot see it.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hermes_cli import kanban_run_worker as rw
from hermes_cli import kanban_run_worker_sandbox as sb
from tests.hermes_cli.test_kanban_run_worker import (  # fixtures and helpers
    _restore_writable, _run_card, conn, kanban_home, repo)


def _cfg(**section):
    return {"kanban": {"run_worker": section}}


def test_defaults_are_safe_for_anyone():
    sandbox = sb.load_sandbox({})
    assert sandbox == sb.RunWorkerSandbox()
    assert sandbox.docker_args() == []  # the environment's Docker
    assert sb.artifacts_root(sandbox, "/board") == Path("/board")  # the board's own folder
    assert sb.load_sandbox(_cfg()) == sandbox and sb.load_sandbox({"kanban": None}) == sandbox


def test_every_value_comes_from_config(tmp_path):
    sandbox = sb.load_sandbox(_cfg(
        docker_host="unix:///tmp/runner.sock", colima_profile="runner", image="runner:local",
        run_artifacts_root=str(tmp_path / "artifacts"), vm_cpus=4, vm_memory_gib=8, vm_disk_gib=60,
        vm_mounts=[{"path": str(tmp_path), "writable": True}, {"path": "/srv/ref"}, "/srv/plain"]))
    assert sandbox.docker_args() == ["--host", "unix:///tmp/runner.sock"]
    assert sandbox.colima_profile == "runner" and sandbox.image == "runner:local"
    assert sb.artifacts_root(sandbox, "/board") == tmp_path / "artifacts"
    assert sandbox.vm_mounts == (sb.VmMount(str(tmp_path), True), sb.VmMount("/srv/ref", False),
                                 sb.VmMount("/srv/plain", False))
    assert (sandbox.vm_cpus, sandbox.vm_memory_gib, sandbox.vm_disk_gib) == (4, 8.0, 60)
    assert sb.load_sandbox(_cfg(docker_context="runner")).docker_args() == ["--context", "runner"]


def test_home_relative_paths_expand(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    sandbox = sb.load_sandbox(_cfg(run_artifacts_root="~/runs", vm_mounts=[{"path": "~", "writable": True}]))
    assert sandbox.run_artifacts_root == str(tmp_path / "runs")
    assert sandbox.vm_mounts[0].path == str(tmp_path)


@pytest.mark.parametrize("section, key", [
    ({"docker_host": "unix:///a", "docker_context": "b"}, "not both"),
    ({"run_artifacts_root": "relative/dir"}, "run_artifacts_root must be an absolute path"),
    ({"vm_mounts": "/not/a/list"}, "vm_mounts must be a list"),
    ({"vm_mounts": [{"writable": True}]}, "vm_mounts entries need a path"),
    ({"vm_mounts": [{"path": "/x", "writable": "yes"}]}, "writable must be true or false"),
    ({"vm_cpus": 0}, "vm_cpus must be a positive number"),
    ({"image": 5}, "image must be a string"),
])
def test_invalid_config_is_refused_naming_the_key(section, key):
    with pytest.raises(sb.SandboxConfigError, match=key):
        sb.load_sandbox(_cfg(**section))
    with pytest.raises(sb.SandboxConfigError, match="kanban.run_worker"):
        sb.load_sandbox(_cfg(**section))


def test_image_precedence():
    base = {"TERMINAL_DOCKER_IMAGE": "profile:img"}
    assert rw.run_worker_image(_cfg(image="new:img"), base) == "new:img"
    both = {"kanban": {"run_worker": {"image": "new:img"}, "run_worker_image": "old:img"}}
    assert rw.run_worker_image(both, base) == "new:img"
    assert rw.run_worker_image({"kanban": {"run_worker_image": "old:img"}}, base) == "old:img"
    assert rw.run_worker_image({}, base) == "profile:img"


def test_boundary_runs_on_the_configured_daemon_with_the_label(conn, kanban_home, repo):
    repo, base = repo
    _run_id, shot, checkout, task_id = _run_card(conn, kanban_home, repo, base)
    try:
        b = rw.prepare_boundary(conn, board_root=kanban_home, task_id=task_id, attempt=1,
                                checkout=checkout, image="")
        config = _cfg(docker_host="unix:///tmp/runner.sock", image="runner:local")
        b = rw.with_sandbox(b, config, {"TERMINAL_DOCKER_IMAGE": "profile:img"})
        assert (b.image, b.docker_host, b.docker_context) == ("runner:local", "unix:///tmp/runner.sock", "")
        assert rw.RunWorkerBoundary.from_dict(b.as_dict()) == b  # saved with the handoff request
        scope = rw.terminal_scope(b, {"TERMINAL_DOCKER_HOST": "unix:///operator.sock"})
        assert scope["TERMINAL_DOCKER_HOST"] == "unix:///tmp/runner.sock"
        assert scope["TERMINAL_DOCKER_CONTEXT"] == ""
        assert json.loads(scope["TERMINAL_DOCKER_LABELS"]) == {"hermes-epic-runner": "1"}
        # A boundary recorded before this change (no daemon fields) still loads.
        old = {k: v for k, v in b.as_dict().items() if k not in ("docker_host", "docker_context")}
        assert rw.RunWorkerBoundary.from_dict(old).docker_host == ""
    finally:
        _restore_writable(shot.path)


def test_required_paths_name_the_config_key_to_change(conn, kanban_home, repo):
    repo, base = repo
    _run_id, shot, checkout, task_id = _run_card(conn, kanban_home, repo, base)
    try:
        b = rw.prepare_boundary(conn, board_root=kanban_home, task_id=task_id, attempt=1,
                                checkout=checkout, image="img")
        required = {e["path"]: e["hint"] for e in json.loads(rw.terminal_scope(b)["TERMINAL_DOCKER_REQUIRED_PATHS"])}
        assert set(required) == {str(Path(checkout) / ".git"), b.git_dir, b.snapshot, b.web_cache}
        for path in (b.snapshot, b.web_cache):
            assert "kanban.run_worker.run_artifacts_root" in required[path]
        assert "kanban.run_worker.vm_mounts" in required[b.git_dir]
        # A checkout in <repo>/.worktrees names the repository's share; an old-location one, the root.
        from hermes_cli.worktree_paths import is_managed_worktree
        want = "vm_mounts" if is_managed_worktree(checkout) else "run_artifacts_root"
        assert f"kanban.run_worker.{want}" in required[str(Path(checkout) / ".git")]
    finally:
        _restore_writable(shot.path)


def test_attempt_folder_lives_under_the_configured_artifacts_root(conn, kanban_home, repo, tmp_path):
    repo, base = repo
    _run_id, shot, checkout, task_id = _run_card(conn, kanban_home, repo, base)
    root = sb.artifacts_root(sb.load_sandbox(_cfg(run_artifacts_root=str(tmp_path / "shared"))), kanban_home)
    try:
        b = rw.prepare_boundary(conn, board_root=root, task_id=task_id, attempt=1, checkout=checkout, image="img")
        assert Path(b.attempt_dir).is_relative_to(tmp_path / "shared")
        assert Path(b.web_cache).is_dir() and Path(b.web_cache).is_relative_to(tmp_path / "shared")
        assert not (kanban_home / "epic-runs" / _run_id / "attempts").exists()
    finally:
        _restore_writable(shot.path)
