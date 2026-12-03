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
