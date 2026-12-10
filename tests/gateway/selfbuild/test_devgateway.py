"""The dev gateway instance: install, deploy with a health check, restore on failure.

Every machine effect goes through a fake runner (git is real, ``launchctl`` and the profile
commands are recorded) and a fake health probe: no launchd job is created here."""

import plistlib
import subprocess

import pytest

from gateway.selfbuild.devgateway import DeployFailed, DevGateway
from gateway.selfbuild.settings import parse_settings
from tests.gateway.selfbuild.conftest import git, make_repo


class Machine:
    def __init__(self):
        self.calls, self.loaded, self.health = [], set(), []
        self.fail_kickstart = False

    def run(self, argv, cwd):
        argv = [str(a) for a in argv]
        if argv[0] == "git":
            proc = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, check=False)
            return proc.returncode, (proc.stdout + proc.stderr).strip()
        self.calls.append(argv)
        if argv[0] == "launchctl":
            label = argv[-1].rsplit("/", 1)[-1].removesuffix(".plist")
            if argv[1] == "print":
                return (0, "") if label in self.loaded else (113, "not found")
            if argv[1] == "bootstrap":
                self.loaded.add(label)
            if argv[1] == "bootout":
                self.loaded.discard(label)
            if argv[1] == "kickstart" and self.fail_kickstart:
                return 1, "kickstart failed"
        return 0, ""

    def probe(self):
        return self.health.pop(0) if self.health else None

    def launchctl(self, verb):
        return [c for c in self.calls if c[0] == "launchctl" and c[1] == verb]


@pytest.fixture
def dev(tmp_path):
    repo = make_repo(tmp_path / "hermes-agent", "local/epic-runner", {"README.md": "one\n"})
    settings = parse_settings({"repos": {"gateway": {"path": str(repo)}}, "dev_gateway": {"health_timeout": 15}})
    machine = Machine()
    gateway = DevGateway(settings, tmp_path / "state", runner=machine.run, health=machine.probe,
                         launch_agents=tmp_path / "LaunchAgents", profile_home=tmp_path / "profiles" / "dev",
                         uid=501, sleep=lambda seconds, cancel: False)
    return gateway, machine, repo


def _commit(repo, name):
    (repo / name).write_text(name)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", name)
    return git(repo, "rev-parse", "HEAD")


def test_install_builds_a_separate_instance_and_never_names_the_live_one(dev, tmp_path):
    gateway, machine, repo = dev
    assert gateway.installed() is False
    with pytest.raises(DeployFailed, match="hermes selfbuild dev-gateway install"):
        gateway.deploy("HEAD", log=lambda line: None)

    status = gateway.install(log=lambda line: None)

    assert gateway.checkout == repo / ".worktrees" / "dev-channel" and (gateway.checkout / ".git").exists()
    assert git(gateway.checkout, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"  # detached
    assert status["installed"] and status["commit"] == git(repo, "rev-parse", "local/epic-runner")
    assert status["jobs"] == {"ai.hermes.dev.gateway": True, "ai.hermes.dev.dashboard": True}
    plist = plistlib.loads((tmp_path / "LaunchAgents" / "ai.hermes.dev.gateway.plist").read_bytes())
    assert plist["Label"] == "ai.hermes.dev.gateway" and plist["ProgramArguments"][-1] == "gateway"
    stack = (tmp_path / "state" / "stack.json").read_text()
    assert '"api_port": 8652' in stack and '"dashboard_port": 9121' in stack
    assert str(tmp_path / "profiles" / "dev") in stack
    for name in ("gateway-key", "dashboard-password", "dashboard-signing-key"):
        secret = tmp_path / "state" / "credentials" / name
        assert len(secret.read_text()) >= 32 and secret.stat().st_mode & 0o077 == 0
    assert any(c[-4:] == ["config", "set", "selfbuild.enabled", "false"] for c in machine.calls)
    assert any(c[3:6] == ["profile", "create", "dev"] for c in machine.calls)
    touched = " ".join(" ".join(c) for c in machine.calls)
    assert "ai.hermes.gateway" not in touched and "ai.hermes.dashboard" not in touched
    # A second install keeps the credentials.
    key = (tmp_path / "state" / "credentials" / "gateway-key").read_text()
    gateway.install(log=lambda line: None)
    assert (tmp_path / "state" / "credentials" / "gateway-key").read_text() == key


def test_healthy_deploy_becomes_current_and_rollback_returns(dev):
    gateway, machine, repo = dev
    gateway.install(log=lambda line: None)
    first = git(repo, "rev-parse", "HEAD")
    second = _commit(repo, "two.txt")
    machine.calls.clear()
    machine.health = ["http://127.0.0.1:8652/health: ConnectionRefusedError", None]

    assert gateway.deploy(second, log=lambda line: None) == {"current": second, "previous": first}

    assert git(gateway.checkout, "rev-parse", "HEAD") == second
    assert gateway.state() == {"current": second, "previous": first}
    assert [c[-1] for c in machine.launchctl("kickstart")] == [
        "gui/501/ai.hermes.dev.gateway", "gui/501/ai.hermes.dev.dashboard"]
    gateway.rollback(log=lambda line: None)
    assert git(gateway.checkout, "rev-parse", "HEAD") == first
    assert gateway.state() == {"current": first, "previous": second}


def test_unhealthy_deploy_restores_the_previous_commit(dev):
    gateway, machine, repo = dev
    gateway.install(log=lambda line: None)
    first = git(repo, "rev-parse", "HEAD")
    second = _commit(repo, "two.txt")
    state = gateway.state()
    machine.health = ["health: HTTP 500"] * 3 + [None]

    with pytest.raises(DeployFailed) as failure:
        gateway.deploy(second, log=lambda line: None)

    assert failure.value.rolled_back is True and "previous one is running again" in str(failure.value)
    assert "HTTP 500" in failure.value.detail
    assert git(gateway.checkout, "rev-parse", "HEAD") == first and gateway.state() == state


def test_restart_failure_and_a_dead_previous_are_reported(dev):
    gateway, machine, repo = dev
    gateway.install(log=lambda line: None)
    first = git(repo, "rev-parse", "HEAD")
    second = _commit(repo, "two.txt")
    machine.health = ["down"] * 10
    with pytest.raises(DeployFailed) as failure:
        gateway.deploy(second, log=lambda line: None)
    assert failure.value.rolled_back is False and "unhealthy too" in str(failure.value)
    assert git(gateway.checkout, "rev-parse", "HEAD") == first
    with pytest.raises(DeployFailed, match="no previous commit"):
        gateway.rollback(log=lambda line: None)
    with pytest.raises(DeployFailed):
        gateway.deploy("no-such-ref", log=lambda line: None)
    assert git(gateway.checkout, "rev-parse", "HEAD") == first


def test_install_pins_the_dev_api_server_to_its_own_port():
    """A cloned profile carries live's port in config, and config wins over the launcher's env."""
    import inspect

    from gateway.selfbuild import devgateway

    source = inspect.getsource(devgateway.DevGateway.install) if hasattr(devgateway, "DevGateway") else \
        inspect.getsource(devgateway)
    for key in ("platforms.api_server.enabled", "platforms.api_server.extra.port", "platforms.api_server.extra.host"):
        assert key in source
