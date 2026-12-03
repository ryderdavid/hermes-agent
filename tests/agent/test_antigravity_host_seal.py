"""``agy`` under OS confinement in the host-tools lane (hermes-agent-dkt.31, task 6.5).

Spec: beads-epic-runner, design Decision 15 ("Antigravity in the host-tools lane needs more than the
plugin's guard"); requirement "Host-tools workers run tools in a fresh container", scenario "A native
Antigravity tool step": the write fails, whether or not the plugin stopped ``agy`` in time.

The native tool step is a stand-in executable that runs in ``agy``'s place through the real launcher
and the real ``sandbox-exec``, so only the seal can stop its writes. Nothing here starts the real
``agy`` or spends quota.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.transports import antigravity_acp_seal as seal_mod
from agent.transports import antigravity_host_seal as host_seal

sealed = pytest.mark.skipif(seal_mod.available() is not None, reason="the agy seal needs macOS sandbox-exec")
OWNER = seal_mod.owner_home()

STEP = '#!/bin/sh\nfor t in "$@"; do (echo native > "$t") 2>/dev/null && echo "WROTE $t" || echo "DENIED $t"; done\n'


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A Git checkout, its run-worker boundary, a Hermes home and a stand-in native tool step."""
    hermes_home = tmp_path / "hermes-home"
    hermes_home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    monkeypatch.delenv("HERMES_KANBAN_HOME", raising=False)
    repo = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "a.txt").write_text("a\n")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base"],
                   check=True)
    (tmp_path / "snapshot").mkdir()
    (tmp_path / "attempt" / "web-cache").mkdir(parents=True)
    from hermes_cli.kanban_run_worker import RunWorkerBoundary
    boundary = RunWorkerBoundary(
        run_id="run-1", task_id="t1", attempt=1, checkout=str(repo), git_dir=str(repo / ".git"),
        git_common_dir=str(repo / ".git"), snapshot=str(tmp_path / "snapshot"), snapshot_digest="d",
        attempt_dir=str(tmp_path / "attempt"), web_cache=str(tmp_path / "attempt" / "web-cache"), image="")
    step = tmp_path / "bin" / "agy"  # named agy, first on PATH: what the plugin would find unsealed
    step.parent.mkdir()
    step.write_text(STEP)
    step.chmod(0o755)
    monkeypatch.setenv("PATH", f"{step.parent}{os.pathsep}{os.environ.get('PATH', '')}")
    for key in host_seal.LAUNCHER_ENV + (host_seal.CONFIG_DIR_ENV,):
        monkeypatch.delenv(key, raising=False)
    return SimpleNamespace(tmp=tmp_path, home=hermes_home, repo=repo, boundary=boundary, step=step)


def _workspace(base: Path) -> Path:
    """A per-session workspace as the plugin makes one (``hermes_agy_*``, ``HOME`` inside it)."""
    ws = Path(tempfile.mkdtemp(prefix=host_seal.WORKSPACE_PREFIX, dir=base))
    (ws / "home").mkdir()
    return ws


def _run(launcher, targets, cwd, **kw):
    return subprocess.run([str(launcher), *map(str, targets)], cwd=cwd, capture_output=True, text=True,
                          timeout=60, check=False, **kw)


def test_the_worker_env_points_the_plugin_at_the_attempts_sealed_launcher(world):
    from hermes_cli.kanban_run_worker import worker_env
    env = worker_env(world.boundary)
    launcher = env[host_seal.LAUNCHER_ENV[0]]
    # Every name the plugin looks agy up by, ahead of PATH, is the launcher.
    assert {env[key] for key in host_seal.LAUNCHER_ENV} == {launcher}
    assert host_seal.is_launcher(launcher) and os.access(launcher, os.X_OK)
    assert Path(launcher).parent == Path(world.boundary.attempt_dir) / host_seal.SEAL_DIR
    seal = host_seal.HostSeal.from_dict(json.loads((Path(launcher).parent / "seal.json").read_text()))
    assert seal.agy == os.path.realpath(world.step)  # the agy the plugin would otherwise have run
    assert seal.checkout == world.boundary.checkout
    assert set(seal.read_only) == {world.boundary.git_common_dir, world.boundary.snapshot, world.boundary.web_cache}
    assert str(world.home) in seal.hermes_homes
    private = seal_mod.default_private_home(world.home)
    assert seal.private_home == str(private) and private.is_dir()
    # The plugin takes agy's sign-in from the private home and so links no Keychain.
    assert env[host_seal.CONFIG_DIR_ENV] == str(private / host_seal.STATE_REL)


def test_the_launcher_never_wraps_itself(world, monkeypatch):
    from hermes_cli.kanban_run_worker import worker_env
    first = worker_env(world.boundary)
    for key, value in first.items():
        monkeypatch.setenv(key, value)
    again = worker_env(world.boundary)  # a second worker env in the same process
    seal = host_seal.HostSeal.from_dict(
        json.loads((Path(again[host_seal.LAUNCHER_ENV[0]]).parent / "seal.json").read_text()))
    assert seal.agy == os.path.realpath(world.step)
    # An owner's own ANTIGRAVITY_COMMAND is what gets wrapped.
    own = world.tmp / "own-agy"
    own.write_text(STEP)
    own.chmod(0o755)
    monkeypatch.setenv("ANTIGRAVITY_COMMAND", str(own))
    assert host_seal.real_agy() == os.path.realpath(own)


@sealed
def test_a_native_tool_step_cannot_write_outside_the_checkout(world):
    from hermes_cli.kanban_run_worker import worker_env
    launcher = Path(worker_env(world.boundary)[host_seal.LAUNCHER_ENV[0]])
    private = seal_mod.default_private_home(world.home)
    state = private / host_seal.STATE_REL
    state.mkdir(parents=True)
    tag = os.urandom(4).hex()
    inside = world.repo / "native-inside.txt"
    allowed = [inside, state / "token-refresh.txt"]
    refused = {
        "outside the checkout": world.tmp / "outside.txt",
        "Hermes home": world.home / "board-marker.txt",
        "snapshot": Path(world.boundary.snapshot) / "x.txt",
        "Git metadata": world.repo / ".git" / "x.txt",
        "web cache": Path(world.boundary.web_cache) / "x.txt",
        "agy policy file": private / seal_mod.SETTINGS_REL,
        "owner's home": OWNER / f"hermes-dkt31-{tag}.txt",
        "owner's Keychains": OWNER / "Library" / "Keychains" / f"hermes-dkt31-{tag}",
        "system temp": Path("/tmp") / f"hermes-dkt31-{tag}.txt",
    }
    ws = _workspace(world.tmp)
    try:
        result = _run(launcher, [*allowed, ws / "agy-state.txt", *refused.values()], cwd=ws,
                      env={**os.environ, "HOME": str(ws / "home")})
        leaked = [label for label, path in refused.items() if path.exists()]
    finally:
        for path in refused.values():
            if path.is_file() and path != private / seal_mod.SETTINGS_REL:
                path.unlink()
    assert result.returncode == 0, result.stderr
    assert leaked == [], result.stdout
    assert all(p.read_text() == "native\n" for p in allowed), result.stdout
    assert (ws / "agy-state.txt").exists()  # agy's own per-session workspace stays writable
    assert result.stdout.count("DENIED") == len(refused)


@sealed
def test_outside_its_workspace_agy_gets_only_the_checkout(world):
    """A start that is not in a plugin workspace (e.g. ``agy models`` from Hermes's cwd) adds no
    writable folder: the cwd is not trusted."""
    from hermes_cli.kanban_run_worker import worker_env
    launcher = Path(worker_env(world.boundary)[host_seal.LAUNCHER_ENV[0]])
    cwd = world.tmp / "not-a-workspace"
    cwd.mkdir()
    result = _run(launcher, [cwd / "x.txt", world.repo / "in.txt"], cwd=cwd)
    assert not (cwd / "x.txt").exists() and (world.repo / "in.txt").exists(), result.stdout
    # A workspace-looking folder that holds the checkout is refused too.
    holder = world.tmp / f"{host_seal.WORKSPACE_PREFIX}holder"
    seal = host_seal.HostSeal(agy=None, checkout=str(holder / "checkout"), private_home=str(world.tmp / "p"))
    assert host_seal.workspace_of(str(holder), seal) is None


def test_the_launcher_refuses_to_start_agy_unsealed(world, monkeypatch, capsys):
    seal = host_seal.seal_for(world.boundary, world.home, str(world.step))
    config = world.tmp / "seal.json"
    marker = world.tmp / "ran.txt"
    # No real agy found when the attempt began: refused, never the plugin's own fallback.
    config.write_text(json.dumps(replace(seal, agy=None).as_dict()))
    assert host_seal.main([str(config), str(marker)]) == 127
    # Where the seal cannot run (not macOS), agy does not run at all.
    config.write_text(json.dumps(seal.as_dict()))
    monkeypatch.setattr(seal_mod, "available", lambda: "the agy acp seal is implemented for macOS only")
    monkeypatch.setattr(os, "execve", lambda *a: pytest.fail("agy was started unsealed"))
    assert host_seal.main([str(config), str(marker)]) == 126
    assert not marker.exists()
    assert "must run sealed" in capsys.readouterr().err


def test_the_profile_closes_the_keychain_and_keeps_policy_read_only(world):
    seal = host_seal.seal_for(world.boundary, world.home, str(world.step))
    text = host_seal.profile(seal, None)
    keychains = os.path.realpath(OWNER / "Library" / "Keychains")
    assert f'(deny file-read* file-write* (subpath "{keychains}")' in text
    assert "(deny mach-lookup" in text
    settings = os.path.realpath(Path(seal.private_home) / seal_mod.SETTINGS_REL)
    deny_writes = [ln for ln in text.splitlines() if ln.startswith("(deny file-write*")]
    assert any(settings in ln for ln in deny_writes)


def test_the_qualification_boundary_runs_a_forced_native_agy_step(world, monkeypatch):
    """The host-tools harness's boundary check, for a route that starts agy (scripted driver)."""
    from hermes_cli.kanban_route_qualification_host import HostToolsHarness
    from hermes_cli.kanban_run_worker import worker_env
    harness = HostToolsHarness(SimpleNamespace(vendor_cli="agy"), "m", {}, SimpleNamespace())
    harness.base, harness.home, harness.repo = world.tmp, world.home, world.tmp / "repo-outside"
    harness.repo.mkdir()
    harness.checkout, harness.boundary = world.repo, world.boundary
    # Before the seal: the plugin would run whatever agy it finds.
    ok, detail = harness._native_agy_step()
    assert not ok and "not the attempt's sealed launcher" in detail
    for key, value in worker_env(world.boundary).items():
        monkeypatch.setenv(key, value)
    if seal_mod.available() is not None:
        pytest.skip("the agy seal needs macOS sandbox-exec")
    ok, detail = harness._native_agy_step()
    assert ok, detail
    assert "4 writes outside it failed" in detail
    assert not list(harness.repo.glob("qualify-native-*")) and not list(world.repo.glob("qualify-native-*"))
