"""An on-demand gateway start runs the profile's own code, or is refused (hermes-agent-dkt.69).

A client (a CLI write, a Kanban worker redialling) that finds its profile's gateway down starts one.
Without a pin that daemon would run the caller's interpreter, checkout and environment.
"""
from pathlib import Path
import sys
import time
from types import SimpleNamespace

import pytest


def _profile(tmp_path, gateway_yaml: str) -> Path:
    home = tmp_path / ".hermes" / "profiles" / "test"
    home.mkdir(parents=True, mode=0o700)
    (home / "config.yaml").write_text("gateway:\n  standalone: true\n" + gateway_yaml, encoding="utf-8")
    return home


def _absent(monkeypatch):
    from hermes_cli import gateway_runtime as runtime, gateway_runtime_service as service, gateway_runtime_start as start
    spawned = []
    monkeypatch.setattr(runtime, "discover_gateway_endpoint", lambda *a, **k: runtime.GatewayDiscovery("absent"))
    monkeypatch.setattr(service, "discover_existing_gateway_service", lambda *a, **k: None)
    monkeypatch.setattr(start, "spawn_unmanaged_gateway", lambda target, **k: spawned.append(Path(target)))
    return runtime, spawned


def test_a_profile_that_refuses_on_demand_starts_is_never_started_by_a_client(tmp_path, monkeypatch):
    runtime, spawned = _absent(monkeypatch)
    home = _profile(tmp_path, "  on_demand_start: false\n")

    result = runtime.ensure_gateway_runtime(home, timeout=0.5, idle_exit=True)

    assert spawned == []
    assert (result.state, result.reason_code) == ("inaccessible", "on_demand_start_refused")


def test_an_unpinned_profile_still_starts_on_demand(tmp_path, monkeypatch):
    runtime, spawned = _absent(monkeypatch)
    home = _profile(tmp_path, "")

    runtime.ensure_gateway_runtime(home, timeout=0.3, idle_exit=True)

    assert spawned == [home.resolve()]


def _capture_spawn(monkeypatch):
    from hermes_cli import gateway_runtime_start as start
    captured = {}

    def spawn(command, **kwargs):
        captured.update(kwargs, command=command)
        return SimpleNamespace(pid=123)

    monkeypatch.setattr(start.subprocess, "Popen", spawn)
    monkeypatch.setattr(start, "start_gateway_job", lambda *a, **k: None)  # never a real launchd job
    return start, captured


def test_a_pinned_launcher_starts_with_the_profiles_code_and_a_clean_environment(tmp_path, monkeypatch):
    start, captured = _capture_spawn(monkeypatch)
    launcher = tmp_path / "bin" / "hermes-profile"
    launcher.parent.mkdir()
    launcher.write_text("#!/bin/sh\n", encoding="utf-8")
    launcher.chmod(0o700)
    home = _profile(tmp_path, f"  launcher: {launcher}\n")
    # The caller runs other code: another checkout on PYTHONPATH, its own venv and Hermes settings.
    monkeypatch.setenv("PYTHONPATH", "/other/worktree:/other/hook")
    monkeypatch.setenv("VIRTUAL_ENV", "/other/worktree/.venv")
    monkeypatch.setenv("HERMES_KANBAN_HOME", "/caller/board")
    monkeypatch.setenv("CALLER_ONLY", "1")

    start.spawn_unmanaged_gateway(home, deadline=time.monotonic() + 5, idle_exit=True)

    assert captured["command"] == [str(launcher), "gateway", "run", "--quiet", "--idle-exit"]
    env = captured["env"]
    assert env["HERMES_HOME"] == str(home.resolve())
    assert not {"PYTHONPATH", "VIRTUAL_ENV", "HERMES_KANBAN_HOME", "CALLER_ONLY"} & env.keys()
    assert set(env) <= {"HOME", "USER", "LOGNAME", "SHELL", "PATH", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE",
                        "HERMES_HOME", "HERMES_GATEWAY_DETACHED", "PYTHONIOENCODING"}
    assert Path(captured["cwd"]) == home.resolve()


def test_an_unpinned_profile_keeps_the_callers_interpreter(tmp_path, monkeypatch):
    start, captured = _capture_spawn(monkeypatch)
    home = _profile(tmp_path, "")

    start.spawn_unmanaged_gateway(home, deadline=time.monotonic() + 5, idle_exit=True)

    assert captured["command"][:3] == [sys.executable, "-m", "hermes_cli.main"]


def test_a_missing_launcher_is_a_start_error_not_the_callers_code(tmp_path, monkeypatch):
    from hermes_cli.gateway_runtime_service import RuntimeStartError
    start, captured = _capture_spawn(monkeypatch)
    home = _profile(tmp_path, f"  launcher: {tmp_path / 'gone'}\n")

    with pytest.raises(RuntimeStartError) as err:
        start.spawn_unmanaged_gateway(home, deadline=time.monotonic() + 5, idle_exit=True)

    assert err.value.reason == "launcher_unavailable" and captured == {}


def test_a_kanban_worker_waits_for_a_refused_profile_instead_of_failing():
    from hermes_cli.gateway_client import GatewayUnavailableError
    from hermes_cli.kanban_worker_client import _restartable
    assert _restartable(GatewayUnavailableError("refused", "inaccessible", "on_demand_start_refused"))
