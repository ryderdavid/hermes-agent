"""install.sh / restart_helper_install.py: render, idempotence, dry-run, status, uninstall.

Everything is rooted in a temp HOME/HERMES_HOME with a temp LaunchAgents dir and a fake
launchctl, so no real LaunchAgent is written or queried. hermes-agent-166.
"""

from __future__ import annotations

import os
import plistlib
import stat
import subprocess
import sys

import pytest

from restart_helper_install import LABEL, main
from restart_helper_protocol import HelperPaths, read_json
from tests.helper.conftest import HELPER_DIR, REPO_ROOT

pytestmark = pytest.mark.platforms("posix")


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    hermes_home = home / ".hermes"
    hermes_home.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    fake_launchctl = tmp_path / "launchctl"
    fake_launchctl.write_text("#!/bin/sh\necho 'state = running'\necho 'pid = 77'\n")
    fake_launchctl.chmod(0o755)
    agents = tmp_path / "LaunchAgents"
    base = ["--hermes-bin", "/usr/bin/true", "--checkout", str(REPO_ROOT), "--launch-agents-dir", str(agents),
            "--launchctl-bin", str(fake_launchctl), "--python", sys.executable]
    return {"home": home, "hermes_home": hermes_home.resolve(), "agents": agents, "base": base,
            "plist": agents / f"{LABEL}.plist"}


def _snapshot(*roots):
    return sorted(str(p) for root in roots if root.exists() for p in root.rglob("*"))


def test_dry_run_writes_nothing(env, capsys):
    before = _snapshot(env["home"], env["agents"])

    assert main(["install", "--dry-run", *env["base"]]) == 0

    out = capsys.readouterr().out
    assert _snapshot(env["home"], env["agents"]) == before
    assert f"launchctl bootstrap gui/{os.getuid()} {env['plist']}" in out
    assert "<string>ai.hermes.restart-helper</string>" in out


def test_install_renders_plist_config_and_private_dirs(env, capsys):
    assert main(["install", *env["base"]]) == 0
    out = capsys.readouterr().out

    plist = plistlib.loads(env["plist"].read_bytes())
    hermes_home = str(env["hermes_home"])
    assert plist["Label"] == LABEL and plist["KeepAlive"] is True and plist["RunAtLoad"] is True
    assert plist["ProgramArguments"] == [sys.executable, "-I", str(HELPER_DIR / "restart_helper_daemon.py"),
                                         "--hermes-home", hermes_home]
    assert set(plist["EnvironmentVariables"]) == {"HERMES_HOME", "HOME", "PATH", "PYTHONUNBUFFERED"}
    assert plist["EnvironmentVariables"]["HERMES_HOME"] == hermes_home
    assert plist["StandardOutPath"].startswith(f"{hermes_home}/logs/restart-helper")
    paths = HelperPaths.for_home(env["hermes_home"])
    assert read_json(paths.config_file)["hermes_bin"] == "/usr/bin/true"
    assert stat.S_IMODE(os.stat(paths.config_file).st_mode) == 0o600
    for directory in (paths.root, paths.requests, paths.results):
        assert stat.S_IMODE(os.stat(directory).st_mode) == 0o700
    assert out.rstrip().splitlines()[-3] == f"  launchctl bootstrap gui/{os.getuid()} {env['plist']}"


def test_install_is_idempotent_and_keeps_config(env, capsys):
    main(["install", *env["base"]])
    paths = HelperPaths.for_home(env["hermes_home"])
    config = read_json(paths.config_file)
    capsys.readouterr()

    assert main(["install", *env["base"], "--gateway-port", "9999"]) == 0

    out = capsys.readouterr().out
    assert "plist: unchanged" in out and "kept existing" in out
    assert read_json(paths.config_file) == config
    assert main(["install", *env["base"], "--gateway-port", "9999", "--rewrite-config"]) == 0
    assert read_json(paths.config_file)["gateway_port"] == 9999


def test_install_refuses_unusable_hermes_bin(env, capsys):
    base = [a if a != "/usr/bin/true" else "/nonexistent/hermes" for a in env["base"]]
    assert main(["install", *base]) == 1
    assert not env["plist"].exists()


def test_status_reports_without_writing(env, capsys):
    main(["install", *env["base"]])
    capsys.readouterr()

    assert main(["status", *env["base"]]) == 0

    out = capsys.readouterr().out
    assert "launchd: loaded" in out and "pid = 77" in out and "(0o700)" in out


def test_uninstall_prints_bootout_and_keeps_data_unless_purged(env, capsys):
    main(["install", *env["base"]])
    paths = HelperPaths.for_home(env["hermes_home"])

    assert main(["uninstall", "--dry-run", *env["base"]]) == 0
    assert env["plist"].exists()
    assert main(["uninstall", *env["base"]]) == 0
    out = capsys.readouterr().out
    assert f"launchctl bootout gui/{os.getuid()}/{LABEL}" in out
    assert not env["plist"].exists() and paths.root.exists()
    assert main(["uninstall", "--purge", *env["base"]]) == 0
    assert not paths.root.exists()


def test_shell_wrapper_runs_the_installer(env):
    completed = subprocess.run(["bash", str(HELPER_DIR / "install.sh"), "--dry-run", *env["base"]],
                               capture_output=True, text=True, timeout=60, check=False)
    assert completed.returncode == 0, completed.stderr
    assert "launchctl bootstrap gui/" in completed.stdout
    assert not env["plist"].exists()
