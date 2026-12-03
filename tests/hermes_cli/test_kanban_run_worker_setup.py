"""``hermes kanban run-worker setup`` / ``cleanup`` (hermes-agent-dkt.40).

The colima and docker CLIs are mocked: these tests never start, stop or delete a real Colima
profile and never talk to a real Docker daemon.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from hermes_cli import kanban_run_worker_setup as setup
from hermes_cli.kanban_run_worker_sandbox import RunWorkerSandbox, VmMount, load_sandbox

COLIMA, DOCKER = "/fake/bin/colima", "/fake/bin/docker"
SOCKET = "unix:///fake/colima/runner/docker.sock"


class FakeHost:
    """The colima and docker CLIs. ``profiles`` maps a profile name to its ``colima list`` row;
    ``containers`` maps a docker target (tuple of global flags) to ``[(id, label value)]``."""

    def __init__(self, colima_home: Path):
        self.colima_home = colima_home
        self.calls: list[list[str]] = []
        self.envs: list[dict | None] = []
        self.context = "colima"
        self.profiles: dict[str, dict] = {}
        self.containers: dict[tuple, list[tuple[str, str]]] = {}
        self.fail: set[str] = set()

    def write_mounts(self, profile: str, mounts: list[tuple[str, bool]]):
        folder = self.colima_home / profile
        folder.mkdir(parents=True, exist_ok=True)
        lines = ["cpu: 2", "mounts:"] + [f"  - location: {p}\n    writable: {str(w).lower()}" for p, w in mounts]
        (folder / "colima.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")

    def __call__(self, argv, *, env=None, timeout=None):
        self.calls.append(list(argv))
        self.envs.append(env)
        out, rc = "", 0
        if argv[0] == COLIMA:
            sub = argv[1]
            if sub in self.fail:
                return subprocess.CompletedProcess(argv, 1, "", f"colima {sub} failed")
            if sub == "list":
                out = "\n".join(json.dumps(row) for row in self.profiles.values())
            elif sub == "status":
                out = json.dumps({"docker_socket": SOCKET})
            elif sub == "start" and "--help" in argv:
                out = "      --activate   set as active Docker context on startup (default true)\n"
            elif sub == "start":
                profile = argv[argv.index("-p") + 1]
                self.profiles[profile] = {"name": profile, "status": "Running", "cpus": 2, "memory": 2**31}
                self.context = f"colima-{profile}"  # as if --activate were ignored: setup must restore
            elif sub == "stop":
                self.profiles[argv[argv.index("-p") + 1]]["status"] = "Stopped"
        elif argv[0] == DOCKER:
            flags = tuple(argv[1:3]) if argv[1:2] in (["--host"], ["--context"]) else ()
            rest = argv[1 + len(flags):]
            if rest[:2] == ["context", "show"]:
                out = self.context
            elif rest[:2] == ["context", "use"]:
                self.context = rest[2]
            elif rest[:1] == ["ps"]:
                rows = self.containers.get(flags, [])
                if "--filter" in rest:
                    label = rest[rest.index("--filter") + 1].removeprefix("label=")
                    key, _, value = label.partition("=")
                    assert key == "hermes-epic-runner", rest
                    out = "\n".join(cid for cid, lab in rows if lab == value)
                else:
                    out = "\n".join(f"{cid}\t{lab}" for cid, lab in rows)
            elif rest[:2] == ["rm", "-f"]:
                self.containers[flags] = [r for r in self.containers.get(flags, []) if r[0] != rest[2]]
        elif argv[0] == "bash":
            if "build" in self.fail:
                return subprocess.CompletedProcess(argv, 1, "", "build failed")
        return subprocess.CompletedProcess(argv, rc, out, "")


@pytest.fixture
def host(tmp_path, monkeypatch):
    fake = FakeHost(tmp_path / "colima-home")
    monkeypatch.setenv("COLIMA_HOME", str(fake.colima_home))
    monkeypatch.setattr(setup.shutil, "which", lambda name: COLIMA if name == "colima" else None)
    monkeypatch.setattr(setup, "_docker_exe", lambda: DOCKER)
    return fake


@pytest.fixture
def shared(tmp_path):
    folder = tmp_path / "Code"
    folder.mkdir()
    return folder


def _sandbox(shared, **kw):
    base = dict(docker_host=SOCKET, colima_profile="runner", run_artifacts_root=str(shared / "runs"),
                vm_mounts=(VmMount(str(shared), True),), vm_cpus=4, vm_memory_gib=8)
    return RunWorkerSandbox(**{**base, **kw})


def _colima_calls(host, sub):
    return [c for c in host.calls if c[0] == COLIMA and c[1] == sub and "--help" not in c]


def test_creates_a_missing_profile_from_config_and_restores_the_context(host, shared):
    lines = []
    assert setup.setup(_sandbox(shared), run=host, out=lines.append) == 0
    [start] = _colima_calls(host, "start")
    assert start[:4] == [COLIMA, "start", "-p", "runner"]
    assert ["--cpus", "4"] == start[4:6] and ["--memory", "8"] == start[6:8]
    assert start[start.index("--mount") + 1] == f"{shared}:w"
    assert "--activate=false" in start
    assert host.context == "colima"  # colima start switched it; setup put it back
    [build] = [c for c in host.calls if c[0] == "bash"]
    assert build[1] == str(setup.BUILD_SCRIPT) and build[2] == "hermes-run-worker:local"
    env = host.envs[host.calls.index(build)]
    assert env["DOCKER_HOST"] == SOCKET and env["DOCKER"] == DOCKER and "DOCKER_CONTEXT" not in env
    assert any("set kanban.run_worker.image" in line for line in lines)


def test_context_is_restored_even_when_setup_fails(host, shared):
    host.fail.add("build")
    with pytest.raises(setup.SetupError, match="building"):
        setup.setup(_sandbox(shared), run=host, out=lambda _l: None)
    assert host.context == "colima"


def test_an_up_to_date_running_profile_is_left_alone(host, shared):
    host.profiles["runner"] = {"name": "runner", "status": "Running", "cpus": 4, "memory": 8 * 2**30}
    host.write_mounts("runner", [(str(shared), True)])
    setup.setup(_sandbox(shared), run=host, out=lambda _l: None, build=False)
    assert not _colima_calls(host, "start") and not _colima_calls(host, "stop")


def test_refuses_to_restart_a_profile_running_containers_it_did_not_create(host, shared):
    host.profiles["runner"] = {"name": "runner", "status": "Running", "cpus": 4, "memory": 8 * 2**30}
    host.write_mounts("runner", [("/elsewhere", True)])  # mounts differ: an update needs a restart
    host.containers[("--host", SOCKET)] = [("abc123def4567890", "1"), ("feedfacecafe0000", "")]
    with pytest.raises(setup.SetupError, match="refusing to restart Colima profile runner.*feedfacecafe"):
        setup.setup(_sandbox(shared), run=host, out=lambda _l: None)
    assert not _colima_calls(host, "stop") and not _colima_calls(host, "start")
    assert host.context == "colima"


def test_updates_a_profile_holding_only_its_own_containers(host, shared):
    host.profiles["runner"] = {"name": "runner", "status": "Running", "cpus": 2, "memory": 8 * 2**30}
    host.write_mounts("runner", [(str(shared), True)])
    host.containers[("--host", SOCKET)] = [("abc123def4567890", "1")]
    setup.setup(_sandbox(shared), run=host, out=lambda _l: None, build=False)
    assert len(_colima_calls(host, "stop")) == 1
    [start] = _colima_calls(host, "start")
    assert ["--cpus", "4"] == start[4:6]
    assert host.context == "colima"


def test_never_changes_a_stopped_profile_whose_settings_differ(host, shared):
    host.profiles["runner"] = {"name": "runner", "status": "Stopped", "cpus": 4, "memory": 8 * 2**30}
    host.write_mounts("runner", [("/elsewhere", False)])
    with pytest.raises(setup.SetupError, match="stopped and its settings differ"):
        setup.setup(_sandbox(shared), run=host, out=lambda _l: None)
    assert not _colima_calls(host, "start")


def test_setup_touches_only_the_configured_profile(host, shared):
    for name in ("default", "services"):
        host.profiles[name] = {"name": name, "status": "Running", "cpus": 6, "memory": 12 * 2**30}
    setup.setup(_sandbox(shared), run=host, out=lambda _l: None)
    touched = {c[c.index("-p") + 1] for c in host.calls if c[0] == COLIMA and "-p" in c}
    assert touched == {"runner"}


@pytest.mark.parametrize("change, message", [
    ({"vm_mounts": ()}, "vm_mounts is empty"),
    ({"vm_mounts": (VmMount("/does/not/exist", True),)}, "path does not exist"),
    ({"run_artifacts_root": "/somewhere/else"}, "run_artifacts_root .* is not inside a writable"),
])
def test_config_problems_stop_setup_before_it_changes_anything(host, shared, change, message):
    with pytest.raises(setup.SetupError, match=message):
        setup.setup(_sandbox(shared, **change), run=host, out=lambda _l: None)
    assert host.calls == []


def test_artifacts_root_in_a_read_only_mount_is_refused(host, shared):
    with pytest.raises(setup.SetupError, match="writable"):
        setup.setup(_sandbox(shared, vm_mounts=(VmMount(str(shared), False),)), run=host, out=lambda _l: None)


def test_without_a_profile_setup_only_builds_on_the_configured_daemon(host, shared):
    setup.setup(RunWorkerSandbox(docker_context="runner", image="runner:local"), run=host, out=lambda _l: None)
    assert not [c for c in host.calls if c[0] == COLIMA]
    [build] = [c for c in host.calls if c[0] == "bash"]
    env = host.envs[host.calls.index(build)]
    assert build[2] == "runner:local" and env["DOCKER_CONTEXT"] == "runner" and "DOCKER_HOST" not in env


def test_cleanup_removes_only_labelled_containers_on_the_configured_daemon(host, shared):
    target = ("--host", SOCKET)
    host.containers[target] = [("aaa111", "1"), ("bbb222", ""), ("ccc333", "1")]
    host.containers[()] = [("ddd444", "1")]  # the environment's Docker: not the run workers' daemon
    lines = []
    setup.cleanup(_sandbox(shared), run=host, out=lines.append)
    removed = [c[-1] for c in host.calls if c[0] == DOCKER and "rm" in c]
    assert removed == ["aaa111", "ccc333"]
    assert all(c[1:3] == list(target) for c in host.calls if c[0] == DOCKER)
    assert host.containers[target] == [("bbb222", "")] and host.containers[()] == [("ddd444", "1")]
    assert "Removed 2" in lines[-1]


def test_build_script_and_dockerfile_carry_the_label():
    dockerfile = (setup.REPO_ROOT / "docker" / "run-worker.Dockerfile").read_text(encoding="utf-8-sig")
    assert "FROM python:3.13-slim-bookworm" in dockerfile and "git" in dockerfile
    assert "LABEL hermes-epic-runner=1" in dockerfile
    script = setup.BUILD_SCRIPT.read_text(encoding="utf-8-sig")
    assert "--label hermes-epic-runner=1" in script and "run-worker.Dockerfile" in script


def test_cli_runs_setup_from_config(monkeypatch, shared):
    from hermes_cli import config as hermes_config
    from hermes_cli import kanban as kanban_cli
    seen = {}
    monkeypatch.setattr(hermes_config, "load_config", lambda: {"kanban": {"run_worker": {
        "colima_profile": "runner", "vm_mounts": [{"path": str(shared), "writable": True}]}}})
    monkeypatch.setattr(setup, "setup", lambda sandbox, build: seen.update(sandbox=sandbox, build=build) or 0)
    import argparse
    wrap = argparse.ArgumentParser()
    parser = kanban_cli.build_parser(wrap.add_subparsers(dest="_top"))
    args = parser.parse_args(["run-worker", "setup", "--no-build"])
    assert kanban_cli.kanban_command(args) == 0
    assert seen["build"] is False and seen["sandbox"].colima_profile == "runner"
    assert seen["sandbox"] == load_sandbox(hermes_config.load_config())
    assert "terminal" in kanban_cli.run_slash("run-worker setup")  # never from a chat
