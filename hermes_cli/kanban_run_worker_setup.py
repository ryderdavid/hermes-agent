"""``hermes kanban run-worker setup`` and ``cleanup`` (hermes-agent-dkt.40).

``setup`` makes the configured sandbox real (see :mod:`hermes_cli.kanban_run_worker_sandbox`):

* with ``colima_profile`` set, it creates that Colima profile from ``vm_mounts`` (and the optional
  ``vm_cpus`` / ``vm_memory_gib`` / ``vm_disk_gib``), or updates it when its mounts or size differ.
  It never restarts a profile that holds a container without the ``hermes-epic-runner=1`` label,
  and it does not touch a stopped profile whose settings differ (it cannot see its containers);
* it builds the run-worker image (``docker/run-worker.Dockerfile`` through
  ``scripts/build-run-worker-image.sh``) on the daemon run workers use.

``colima start`` switches the current Docker context, so setup records the context first and puts
it back afterwards, whatever happens. ``cleanup`` removes run-worker containers on that daemon:
only those labelled ``hermes-epic-runner=1``.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Callable, Optional

from hermes_cli.kanban_run_worker_sandbox import (LABEL, LABEL_KEY, LABEL_VALUE, SECTION, SETUP_IMAGE,
                                                  RunWorkerSandbox)

REPO_ROOT = Path(__file__).resolve().parents[1]
BUILD_SCRIPT = REPO_ROOT / "scripts" / "build-run-worker-image.sh"

Runner = Callable[..., subprocess.CompletedProcess]


class SetupError(RuntimeError):
    pass


def _run(argv: list[str], *, env: Optional[dict] = None, timeout: float = 120) -> subprocess.CompletedProcess:
    return subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace",
                          timeout=timeout, env=env,
                          stdin=subprocess.DEVNULL, check=False)


def _ok(run: Runner, argv: list[str], what: str, **kw) -> str:
    result = run(argv, **kw)
    if result.returncode != 0:
        raise SetupError(f"{what} failed: {(result.stderr or result.stdout or '').strip()}")
    return result.stdout or ""


def _docker_exe() -> str:
    from tools.environments.docker import find_docker
    return find_docker() or "docker"


def _inside(path: str, folder: str) -> bool:
    return path == folder or Path(folder) in Path(path).parents


def problems(sandbox: RunWorkerSandbox) -> list[str]:
    """What stops setup before it changes anything."""
    found = []
    if sandbox.colima_profile and not sandbox.vm_mounts:
        found.append(f"{SECTION}.vm_mounts is empty: list the folders the Colima VM may share "
                     f"(run_artifacts_root and the repositories)")
    for mount in sandbox.vm_mounts:
        if not os.path.isdir(mount.path):
            found.append(f"{SECTION}.vm_mounts path does not exist: {mount.path}")
    root = sandbox.run_artifacts_root
    if root and sandbox.vm_mounts and not any(m.writable and _inside(root, m.path) for m in sandbox.vm_mounts):
        found.append(f"{SECTION}.run_artifacts_root ({root}) is not inside a writable "
                     f"{SECTION}.vm_mounts entry")
    return found


# --------------------------------------------------------------------------
# Docker context: colima start switches it; setup puts it back
# --------------------------------------------------------------------------

def current_context(run: Runner) -> Optional[str]:
    result = run([_docker_exe(), "context", "show"])
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def restore_context(previous: Optional[str], run: Runner, out: Callable[[str], None]) -> None:
    if previous and current_context(run) != previous:
        _ok(run, [_docker_exe(), "context", "use", previous], f"restoring Docker context {previous}")
        out(f"Restored Docker context {previous}.")


# --------------------------------------------------------------------------
# Colima
# --------------------------------------------------------------------------

def colima_home() -> Path:
    return Path(os.environ.get("COLIMA_HOME") or "~/.colima").expanduser()


def _colima() -> str:
    exe = shutil.which("colima")
    if not exe:
        raise SetupError(f"colima is not installed; install it or clear {SECTION}.colima_profile")
    return exe


def profile_state(profile: str, run: Runner) -> Optional[dict]:
    """The profile's ``colima list --json`` row, or ``None`` when it does not exist."""
    for line in _ok(run, [_colima(), "list", "--json"], "colima list").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if isinstance(row, dict) and row.get("name") == profile:
            return row
    return None


def profile_socket(profile: str, run: Runner) -> str:
    status = json.loads(_ok(run, [_colima(), "status", "-p", profile, "--json"], f"colima status -p {profile}"))
    socket = status.get("docker_socket") if isinstance(status, dict) else None
    if not socket:
        raise SetupError(f"Colima profile {profile} reports no Docker socket (is its runtime docker?)")
    return socket


def profile_mounts(profile: str) -> Optional[set[tuple[str, bool]]]:
    """The profile's configured mounts from its ``colima.yaml``; ``None`` when unreadable."""
    import yaml
    path = colima_home() / profile / "colima.yaml"
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8-sig"))
    except (OSError, yaml.YAMLError):
        return None
    mounts = data.get("mounts") if isinstance(data, dict) else None
    return {(os.path.normpath(os.path.expanduser(str(m.get("location", "")))), bool(m.get("writable")))
            for m in mounts or [] if isinstance(m, dict) and m.get("location")}


def _wanted_mounts(sandbox: RunWorkerSandbox) -> set[tuple[str, bool]]:
    return {(m.path, m.writable) for m in sandbox.vm_mounts}


def differences(sandbox: RunWorkerSandbox, state: dict) -> list[str]:
    """Settings the existing profile lacks (only the ones configured are compared)."""
    found = []
    current = profile_mounts(sandbox.colima_profile)
    if current != _wanted_mounts(sandbox):
        found.append(f"mounts {sorted(current or [])} -> {sorted(_wanted_mounts(sandbox))}")
    if sandbox.vm_cpus and state.get("cpus") != sandbox.vm_cpus:
        found.append(f"cpus {state.get('cpus')} -> {sandbox.vm_cpus}")
    if sandbox.vm_memory_gib and state.get("memory") != int(sandbox.vm_memory_gib * 2**30):
        found.append(f"memory {state.get('memory')} bytes -> {sandbox.vm_memory_gib:g} GiB")
    return found


def start_argv(sandbox: RunWorkerSandbox, run: Runner) -> list[str]:
    argv = [_colima(), "start", "-p", sandbox.colima_profile]
    if sandbox.vm_cpus:
        argv += ["--cpus", str(sandbox.vm_cpus)]
    if sandbox.vm_memory_gib:
        argv += ["--memory", f"{sandbox.vm_memory_gib:g}"]
    if sandbox.vm_disk_gib:
        argv += ["--disk", str(sandbox.vm_disk_gib)]
    for mount in sandbox.vm_mounts:
        argv += ["--mount", f"{mount.path}:w" if mount.writable else mount.path]
    # Newer Colima can leave the Docker context alone; the saved context is restored either way.
    if "--activate" in (run([_colima(), "start", "--help"]).stdout or ""):
        argv.append("--activate=false")
    return argv


def foreign_containers(docker: list[str], run: Runner) -> list[str]:
    """IDs of every container on *docker*'s daemon (running or not) without the runner's label."""
    listing = _ok(run, [*docker, "ps", "-a", "--format", f'{{{{.ID}}}}\t{{{{.Label "{LABEL_KEY}"}}}}'],
                  "listing the profile's containers")
    foreign = []
    for line in listing.splitlines():
        cid, _, label = line.partition("\t")
        if cid.strip() and label.strip() != LABEL_VALUE:
            foreign.append(cid.strip())
    return foreign


def ensure_profile(sandbox: RunWorkerSandbox, run: Runner, out: Callable[[str], None]) -> str:
    """Create or update the Colima profile; returns its Docker socket."""
    profile = sandbox.colima_profile
    state = profile_state(profile, run)
    if state is None:
        out(f"Creating Colima profile {profile} ...")
        _ok(run, start_argv(sandbox, run), f"colima start -p {profile}", timeout=900)
        return profile_socket(profile, run)
    changes = differences(sandbox, state)
    running = state.get("status") == "Running"
    if not changes:
        if not running:
            out(f"Starting Colima profile {profile} ...")
            _ok(run, [_colima(), "start", "-p", profile], f"colima start -p {profile}", timeout=900)
        else:
            out(f"Colima profile {profile} is up to date.")
        return profile_socket(profile, run)
    if not running:
        raise SetupError(f"Colima profile {profile} is stopped and its settings differ ({'; '.join(changes)}). "
                         f"Setup will not change a profile whose containers it cannot check: start it "
                         f"(colima start -p {profile}) and rerun setup, or change it yourself.")
    socket = profile_socket(profile, run)
    foreign = foreign_containers([_docker_exe(), "--host", socket], run)
    if foreign:
        raise SetupError(f"refusing to restart Colima profile {profile}: it has {len(foreign)} container(s) "
                         f"that setup did not create (no {LABEL} label): {', '.join(c[:12] for c in foreign)}. "
                         f"Set {SECTION}.colima_profile to a profile used only by run workers.")
    out(f"Updating Colima profile {profile}: {'; '.join(changes)} ...")
    _ok(run, [_colima(), "stop", "-p", profile], f"colima stop -p {profile}", timeout=300)
    _ok(run, start_argv(sandbox, run), f"colima start -p {profile}", timeout=900)
    return profile_socket(profile, run)


# --------------------------------------------------------------------------
# The daemon run workers use, the image, and cleanup
# --------------------------------------------------------------------------

def docker_target(sandbox: RunWorkerSandbox, socket: Optional[str] = None) -> list[str]:
    """Global docker flags for the run workers' daemon: the configured host or context, else the
    managed profile's socket, else none (the environment's Docker)."""
    return sandbox.docker_args() or (["--host", socket] if socket else [])


def build_image(sandbox: RunWorkerSandbox, target: list[str], run: Runner, out: Callable[[str], None]) -> str:
    image = sandbox.image or SETUP_IMAGE
    if not BUILD_SCRIPT.is_file():
        raise SetupError(f"build script missing: {BUILD_SCRIPT}")
    env = {k: v for k, v in os.environ.items() if k not in ("DOCKER_HOST", "DOCKER_CONTEXT")}
    env["DOCKER"] = _docker_exe()
    if target[:1] == ["--host"]:
        env["DOCKER_HOST"] = target[1]
    elif target[:1] == ["--context"]:
        env["DOCKER_CONTEXT"] = target[1]
    out(f"Building {image} ...")
    _ok(run, ["bash", str(BUILD_SCRIPT), image], f"building {image}", env=env, timeout=1800)
    return image


def setup(sandbox: RunWorkerSandbox, *, build: bool = True, run: Runner = _run,
          out: Callable[[str], None] = print) -> int:
    found = problems(sandbox)
    if found:
        raise SetupError("; ".join(found))
    previous = current_context(run)
    try:
        socket = ensure_profile(sandbox, run, out) if sandbox.colima_profile else None
        target = docker_target(sandbox, socket)
        if socket and sandbox.docker_host and sandbox.docker_host != socket:
            out(f"warning: {SECTION}.docker_host ({sandbox.docker_host}) is not Colima profile "
                f"{sandbox.colima_profile}'s socket ({socket})")
        elif socket and not sandbox.docker_args():
            out(f"note: run workers use the environment's Docker until {SECTION}.docker_host is set "
                f"to {socket}")
        if build:
            image = build_image(sandbox, target, run, out)
            if not sandbox.image:
                out(f"note: set {SECTION}.image to {image} so run workers use it")
    finally:
        restore_context(previous, run, out)
    out("Run-worker sandbox is ready.")
    return 0


def cleanup(sandbox: RunWorkerSandbox, *, run: Runner = _run, out: Callable[[str], None] = print) -> int:
    """Remove run-worker containers (``hermes-epic-runner=1``) on the run workers' daemon."""
    socket = None
    if not sandbox.docker_args() and sandbox.colima_profile:
        state = profile_state(sandbox.colima_profile, run)
        if state is None or state.get("status") != "Running":
            out(f"Colima profile {sandbox.colima_profile} is not running; nothing to clean up.")
            return 0
        socket = profile_socket(sandbox.colima_profile, run)
    docker = [_docker_exe(), *docker_target(sandbox, socket)]
    listing = _ok(run, [*docker, "ps", "-a", "--filter", f"label={LABEL}", "--format", "{{.ID}}"],
                  "listing run-worker containers")
    ids = [line.strip() for line in listing.splitlines() if line.strip()]
    for cid in ids:
        _ok(run, [*docker, "rm", "-f", cid], f"removing container {cid[:12]}")
    out(f"Removed {len(ids)} run-worker container(s).")
    return 0
