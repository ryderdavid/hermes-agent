"""Invariant: when a terminal backend's requirements check fails, the human reason is captured so the
CLI startup notice / doctor can tell the user WHY the terminal tool is missing (tools-runtime-01)."""

import subprocess

import pytest

from tools import terminal_tool
import tools.terminal_tool_backends as backends


@pytest.fixture(autouse=True)
def _reset_reason():
    backends._last_unavailable_reason = None
    yield
    backends._last_unavailable_reason = None


def test_docker_binary_missing_captures_reason(monkeypatch):
    monkeypatch.setitem(backends._BACKEND_SPECS, "docker",
                        {"binary": (lambda: None, "version", backends._BACKEND_SPECS["docker"]["binary"][2])})
    assert backends._check_requirements("docker", {}) is False
    reason = backends.terminal_backend_unavailable_reason()
    assert reason and "Docker" in reason


def test_docker_daemon_probe_failure_captures_daemon_reason(monkeypatch):
    monkeypatch.setitem(backends._BACKEND_SPECS, "docker",
                        {"binary": (lambda: "/usr/bin/docker", "version", "unused")})
    monkeypatch.setattr(backends.subprocess, "run",
                        lambda *a, **k: subprocess.CompletedProcess(a[0], 1, b"", b""))
    assert backends._check_requirements("docker", {}) is False
    assert backends.terminal_backend_unavailable_reason()


def test_ssh_unconfigured_captures_reason():
    assert backends._check_requirements("ssh", {"ssh_host": "", "ssh_user": ""}) is False
    assert backends.terminal_backend_unavailable_reason()


def test_successful_check_clears_reason():
    backends._last_unavailable_reason = "stale"
    assert backends._check_requirements("local", {}) is True
    assert backends.terminal_backend_unavailable_reason() is None


def test_check_terminal_requirements_exception_captures_reason(monkeypatch):
    monkeypatch.setattr(terminal_tool, "_get_env_config", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    assert terminal_tool.check_terminal_requirements() is False
    assert "boom" in terminal_tool.terminal_backend_unavailable_reason()


@pytest.mark.parametrize(("config", "target"), [
    ({"docker_host": "unix:///tmp/epic.sock"}, ["--host", "unix:///tmp/epic.sock"]),
    ({"docker_context": "colima-epic"}, ["--context", "colima-epic"]),
    ({"docker_host": "unix:///tmp/epic.sock", "docker_context": "colima-epic"}, ["--host", "unix:///tmp/epic.sock"]),
    ({}, []),
])
def test_docker_probe_targets_the_configured_daemon(monkeypatch, config, target):
    """hermes-agent-dkt.49: the probe asks the daemon the backend will use, not the default one."""
    import tools.environments.docker as docker_env
    monkeypatch.setattr(docker_env, "find_docker", lambda: "/usr/bin/docker")
    seen = []
    monkeypatch.setattr(backends.subprocess, "run",
                        lambda cmd, **k: seen.append(cmd) or subprocess.CompletedProcess(cmd, 0, b"", b""))
    assert backends._check_requirements("docker", config) is True
    assert seen == [["/usr/bin/docker", *target, "version"]]


def test_terminal_requirements_follow_terminal_docker_host(monkeypatch):
    """With the default daemon down and TERMINAL_DOCKER_HOST up, the terminal stays available."""
    import tools.environments.docker as docker_env
    monkeypatch.setenv("TERMINAL_ENV", "docker")
    monkeypatch.setenv("TERMINAL_DOCKER_HOST", "unix:///tmp/epic.sock")
    monkeypatch.delenv("TERMINAL_DOCKER_CONTEXT", raising=False)
    monkeypatch.setattr(docker_env, "find_docker", lambda: "/usr/bin/docker")
    up = ["--host", "unix:///tmp/epic.sock"]
    monkeypatch.setattr(backends.subprocess, "run", lambda cmd, **k: subprocess.CompletedProcess(
        cmd, 0 if cmd[1:3] == up else 1, b"", b""))
    assert terminal_tool.check_terminal_requirements() is True
    assert terminal_tool.terminal_backend_unavailable_reason() is None
