"""Where run-worker containers run: the ``kanban.run_worker`` config (hermes-agent-dkt.40).

Nothing about the sandbox is hard-coded. Every value comes from config, and the defaults are
safe for anyone: the Docker the environment already points at, no managed VM, and the board's
own folder for run artifacts::

    kanban:
      run_worker:
        docker_host: ""          # e.g. unix:///path/to/docker.sock ("" = the environment's Docker)
        docker_context: ""       # or a Docker context name; set at most one of the two
        colima_profile: ""       # a dedicated Colima profile `hermes kanban run-worker setup` manages
        image: ""                # "" = kanban.run_worker_image, else the profile's sandbox image
        run_artifacts_root: ""   # "" = the board's folder; checkouts, snapshots, attempt folders
        vm_mounts: []            # [{path: /abs/folder, writable: true}]: what the VM shares
        vm_cpus: null            # optional Colima sizing for setup
        vm_memory_gib: null
        vm_disk_gib: null

Everything a run-worker container binds lives under ``run_artifacts_root`` (run checkouts, the
snapshot, the attempt folder and its web cache), so one shared folder is enough. Only the
repository's own Git metadata stays in the repository, which must also be shared.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional

SECTION = "kanban.run_worker"
# Every container and image the runner creates carries this label; cleanup removes only these.
LABEL_KEY = "hermes-epic-runner"
LABEL_VALUE = "1"
LABEL = f"{LABEL_KEY}={LABEL_VALUE}"
# The tag `setup` builds when ``image`` is not configured.
SETUP_IMAGE = "hermes-run-worker:local"


class SandboxConfigError(ValueError):
    pass


@dataclass(frozen=True)
class VmMount:
    path: str
    writable: bool = False


@dataclass(frozen=True)
class RunWorkerSandbox:
    docker_host: str = ""
    docker_context: str = ""
    colima_profile: str = ""
    image: str = ""
    run_artifacts_root: str = ""
    vm_mounts: tuple[VmMount, ...] = ()
    vm_cpus: Optional[int] = None
    vm_memory_gib: Optional[float] = None
    vm_disk_gib: Optional[int] = None

    def docker_args(self) -> list[str]:
        """Global ``docker`` flags that select the configured daemon (none: the environment's)."""
        if self.docker_host:
            return ["--host", self.docker_host]
        if self.docker_context:
            return ["--context", self.docker_context]
        return []


def _kanban(config: Any) -> Mapping:
    kanban = config.get("kanban") if isinstance(config, Mapping) else None
    return kanban if isinstance(kanban, Mapping) else {}


def _text(section: Mapping, key: str) -> str:
    value = section.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise SandboxConfigError(f"{SECTION}.{key} must be a string")
    return value.strip()


def _abs_path(raw: str, key: str) -> str:
    path = os.path.expanduser(raw)
    if not os.path.isabs(path):
        raise SandboxConfigError(f"{SECTION}.{key} must be an absolute path: {raw!r}")
    return os.path.normpath(path)


def _positive(section: Mapping, key: str, kind):
    value = section.get(key)
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        raise SandboxConfigError(f"{SECTION}.{key} must be a positive number")
    return kind(value)


def _mounts(raw: Any) -> tuple[VmMount, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        raise SandboxConfigError(f"{SECTION}.vm_mounts must be a list of {{path, writable}}")
    mounts = []
    for item in raw:
        if isinstance(item, str):
            item = {"path": item}
        if not isinstance(item, Mapping) or not isinstance(item.get("path"), str) or not item["path"].strip():
            raise SandboxConfigError(f"{SECTION}.vm_mounts entries need a path: {item!r}")
        writable = item.get("writable", False)
        if not isinstance(writable, bool):
            raise SandboxConfigError(f"{SECTION}.vm_mounts writable must be true or false: {item!r}")
        mounts.append(VmMount(_abs_path(item["path"].strip(), "vm_mounts"), writable))
    return tuple(mounts)


def load_sandbox(config: Any) -> RunWorkerSandbox:
    """The ``kanban.run_worker`` section, validated. A missing section is all defaults;
    ``kanban.run_worker_image`` is still read when ``image`` is not set."""
    kanban = _kanban(config)
    section = kanban.get("run_worker")
    if section is None:
        section = {}
    if not isinstance(section, Mapping):
        raise SandboxConfigError(f"{SECTION} must be a mapping")
    docker_host, docker_context = _text(section, "docker_host"), _text(section, "docker_context")
    if docker_host and docker_context:
        raise SandboxConfigError(f"set {SECTION}.docker_host or {SECTION}.docker_context, not both")
    image = _text(section, "image")
    if not image and isinstance(kanban.get("run_worker_image"), str):
        image = kanban["run_worker_image"].strip()
    root = _text(section, "run_artifacts_root")
    return RunWorkerSandbox(
        docker_host=docker_host, docker_context=docker_context,
        colima_profile=_text(section, "colima_profile"), image=image,
        run_artifacts_root=_abs_path(root, "run_artifacts_root") if root else "",
        vm_mounts=_mounts(section.get("vm_mounts")),
        vm_cpus=_positive(section, "vm_cpus", int), vm_memory_gib=_positive(section, "vm_memory_gib", float),
        vm_disk_gib=_positive(section, "vm_disk_gib", int),
    )


def artifacts_root(sandbox: RunWorkerSandbox, board_root: os.PathLike | str) -> Path:
    """Where a run's checkouts, snapshot and attempt folders live: ``run_artifacts_root``,
    else the board's own folder."""
    return Path(sandbox.run_artifacts_root) if sandbox.run_artifacts_root else Path(board_root)


def artifacts_hint() -> str:
    return (f"set {SECTION}.run_artifacts_root to a folder the Docker VM shares "
            f"(see {SECTION}.vm_mounts, then run `hermes kanban run-worker setup`)")


def repository_hint() -> str:
    return (f"add the repository's folder to {SECTION}.vm_mounts so the Docker VM shares its Git "
            f"metadata, then run `hermes kanban run-worker setup`")
