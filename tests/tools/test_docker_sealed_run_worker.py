"""Sealed Docker sandboxes for epic-run workers (hermes-agent-dkt.13).

Spec: beads-epic-runner Decision 15 and epic-run-workers "Host-tools workers run in a
fresh container" ("API keys and credentials are not inherited"). Docker is mocked here;
tests/integration/test_run_worker_container.py checks the same against real Docker.
"""

from __future__ import annotations

import subprocess

import pytest

from tools.environments import docker as docker_env
from tests.tools.test_docker_environment import _make_dummy_env, _mock_subprocess_run


def _run_args(calls):
    run = [c[0] for c in calls if isinstance(c[0], list) and len(c[0]) >= 2 and c[0][1] == "run"]
    assert run, "docker run should have been called"
    return run[0]


@pytest.fixture
def credential_mounts(monkeypatch):
    mounts = ["-v", "/host/creds.json:/root/.hermes/creds.json:ro"]
    monkeypatch.setattr(docker_env, "_readonly_skill_mount_args", lambda: list(mounts))
    monkeypatch.setattr(docker_env, "find_docker", lambda: "/usr/bin/docker")
    return mounts


def test_unsealed_sandbox_still_gets_credential_mounts(monkeypatch, credential_mounts):
    calls = _mock_subprocess_run(monkeypatch)
    _make_dummy_env()
    assert "/host/creds.json:/root/.hermes/creds.json:ro" in _run_args(calls)


def test_sealed_sandbox_gets_no_credential_mounts_and_no_passthrough(monkeypatch, credential_mounts):
    calls = _mock_subprocess_run(monkeypatch)
    monkeypatch.setattr(docker_env, "resolve_passthrough_env",
                        lambda *a, **k: ({"SKILL_TOKEN": "secret"}, set()))
    original_init = docker_env.DockerEnvironment.__init__

    def init(self, *args, **kwargs):
        original_init(self, *args, sealed=True, **kwargs)
    monkeypatch.setattr(docker_env.DockerEnvironment, "__init__", init)
    env = _make_dummy_env(forward_env=["GITHUB_TOKEN"])
    assert "/host/creds.json:/root/.hermes/creds.json:ro" not in _run_args(calls)
    assert env._forward_env == []
    assert env._resolve_passthrough_env() == ({}, set())


def test_missing_required_path_fails_closed_and_removes_the_container(monkeypatch, credential_mounts):
    calls = _mock_subprocess_run(monkeypatch)
    real_run = docker_env.subprocess.run

    def run(cmd, **kwargs):
        if isinstance(cmd, list) and cmd[1:2] == ["exec"] and cmd[-2:] == ["-e", "/missing"]:
            calls.append((list(cmd), kwargs))
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
        return real_run(cmd, **kwargs)
    monkeypatch.setattr(docker_env.subprocess, "run", run)
    original_init = docker_env.DockerEnvironment.__init__

    def init(self, *args, **kwargs):
        original_init(self, *args, required_paths=["/present", "/missing"], **kwargs)
    monkeypatch.setattr(docker_env.DockerEnvironment, "__init__", init)
    with pytest.raises(RuntimeError, match="not visible inside the container.*/missing"):
        _make_dummy_env()
    assert any(c[0][1:3] == ["rm", "-f"] for c in calls if isinstance(c[0], list))


# --- The configured daemon, labels and fix-it hints (hermes-agent-dkt.40) ---

def _target_mock(monkeypatch, target):
    """``subprocess.run`` mock for a sandbox on another daemon: every docker call must carry
    *target* right after the executable; answers are keyed on the subcommand after it."""
    calls = []

    def _run(cmd, **kwargs):
        calls.append(list(cmd))
        sub = cmd[1 + len(target)] if cmd[1:1 + len(target)] == target else cmd[1]
        if sub == "version":
            return subprocess.CompletedProcess(cmd, 0, stdout="Docker version", stderr="")
        if sub == "run":
            return subprocess.CompletedProcess(cmd, 0, stdout="fake-container-id\n", stderr="")
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
    monkeypatch.setattr(docker_env.subprocess, "run", _run)
    monkeypatch.setattr(docker_env, "_cgroup_limits_ok", None)
    monkeypatch.setattr(docker_env, "_cgroup_limits_by_target", {})
    return calls


def _with_kwargs(monkeypatch, **extra):
    original_init = docker_env.DockerEnvironment.__init__

    def init(self, *args, **kwargs):
        original_init(self, *args, **extra, **kwargs)
    monkeypatch.setattr(docker_env.DockerEnvironment, "__init__", init)


@pytest.mark.parametrize("config, target", [
    ({"docker_host": "unix:///tmp/runner.sock"}, ["--host", "unix:///tmp/runner.sock"]),
    ({"docker_context": "runner"}, ["--context", "runner"]),
])
def test_every_docker_call_goes_to_the_configured_daemon(monkeypatch, credential_mounts, config, target):
    calls = _target_mock(monkeypatch, target)
    _with_kwargs(monkeypatch, sealed=True, required_paths=["/present"], labels={"hermes-epic-runner": "1"},
                 **config)
    env = _make_dummy_env(persist_across_processes=False)
    shells = []
    monkeypatch.setattr(docker_env, "_popen_bash", lambda cmd, stdin_data=None, **kw: shells.append(cmd) or object())
    env._run_bash("echo hi")
    assert shells and shells[0][:len(target) + 2] == ["/usr/bin/docker", *target, "exec"], shells
    env.cleanup()
    env.wait_for_cleanup(timeout=5)
    docker_calls = [c for c in calls if c and c[0] == "/usr/bin/docker"]
    subcommands = {c[1 + len(target)] for c in docker_calls}
    assert {"version", "run", "exec", "stop", "rm"} <= subcommands, subcommands
    stray = [c for c in docker_calls if c[1:1 + len(target)] != target]
    assert not stray, f"docker calls on the environment's daemon: {stray}"


def test_without_a_configured_daemon_the_argv_is_unchanged(monkeypatch, credential_mounts):
    calls = _mock_subprocess_run(monkeypatch)
    _make_dummy_env()
    assert not [c for c, _ in calls if isinstance(c, list) and c[1:2] in (["--host"], ["--context"])]


def test_run_worker_label_on_the_container_and_the_cgroup_probe(monkeypatch, credential_mounts):
    calls = _target_mock(monkeypatch, ["--host", "unix:///tmp/runner.sock"])
    _with_kwargs(monkeypatch, sealed=True, docker_host="unix:///tmp/runner.sock",
                 labels={"hermes-epic-runner": "1", "hermes-agent": "spoofed"})
    _make_dummy_env()
    created = [c for c in calls if c[3:4] == ["run"]]
    assert len(created) == 2, created  # the cgroup probe, then the sandbox
    for argv in created:
        assert "hermes-epic-runner=1" in argv, argv
    sandbox = created[1]
    assert "hermes-agent=1" in sandbox and "hermes-agent=spoofed" not in sandbox


def test_missing_required_path_names_the_config_key_to_change(monkeypatch, credential_mounts):
    calls = _mock_subprocess_run(monkeypatch)
    real_run = docker_env.subprocess.run

    def run(cmd, **kwargs):
        if isinstance(cmd, list) and cmd[1:2] == ["exec"] and cmd[-2:] == ["-e", "/missing"]:
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")
        return real_run(cmd, **kwargs)
    monkeypatch.setattr(docker_env.subprocess, "run", run)
    _with_kwargs(monkeypatch, required_paths=[
        {"path": "/present", "hint": "never shown"},
        {"path": "/missing", "hint": "set kanban.run_worker.run_artifacts_root to a shared folder"}])
    with pytest.raises(RuntimeError) as err:
        _make_dummy_env()
    message = str(err.value)
    assert "/missing" in message and "kanban.run_worker.run_artifacts_root" in message
    assert "never shown" not in message
    assert any(c[0][1:3] == ["rm", "-f"] for c in calls if isinstance(c[0], list))
