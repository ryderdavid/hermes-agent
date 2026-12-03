"""Where epic-run verification runs (beads-epic-runner Decision 7; hermes-agent-dkt.18).

Verification never touches the worker's checkout. It works in:

* **a fresh, self-contained clone** of the candidate (:func:`make_clone`): its own ``.git``, the
  candidate and expected base fetched by SHA from the repository's Git metadata, with hooks and
  fsmonitor pinned off and no global or system Git config. A linked worktree is not used: its Git
  metadata would live in the source repository, outside anything the container mounts;
* **a sealed container** (:class:`SealedContainer`) for every candidate-controlled command. It
  uses the run-worker container's hardening (:mod:`tools.environments.docker`: capabilities
  dropped, no-new-privileges, the host user) and adds: a fresh ``--rm`` container per command, no
  network by default, the clone as the only writable mount, the clone's ``.git`` read-only on top
  of it (so a check cannot plant config that later runs on the host), and an environment of
  exactly the values listed here. Nothing is passed through from this process: no credential, no
  board path, no Hermes home. The board folder is never mounted.

Settings come from ``kanban.run_verify`` in ``config.yaml`` (``docker_host``, ``image``, ``root``,
``network``), falling back to ``kanban.run_worker_image``, the run worker's recorded image, and the
standard Docker client variables (``DOCKER_HOST`` and friends) of this process. ``root`` must be a
folder the Docker VM shares with this host; :meth:`SealedContainer.preflight` fails closed when it
is not, instead of letting the VM bind an empty folder.

:class:`VerifyContextError` means verification could not run. It is never a verdict on the
candidate.
"""

from __future__ import annotations

import os
import subprocess
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional

LABEL = "hermes-epic-runner"
TASK_LABEL = "hermes-run-verify"
_DOCKER_CLIENT_VARS = ("DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG", "DOCKER_CERT_PATH", "DOCKER_TLS_VERIFY")
# Host Git on the verification clone: no hooks, no fsmonitor, no user or system config.
_SAFE_GIT_CONFIG = ("-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
                    "-c", "commit.gpgSign=false")
_GIT_TIMEOUT = 600
# Exit status of ``docker run`` itself failing (daemon error, bad flag): not the command's.
_DOCKER_RUN_ERROR = 125


class VerifyContextError(RuntimeError):
    """Verification could not run here (Docker, the clone, the shared folder): not a verdict."""


@dataclass(frozen=True)
class VerifyContextConfig:
    image: str
    root: Path
    docker_host: Optional[str] = None
    network: bool = False


def load_context_config(*, default_image: Optional[str], default_root: os.PathLike | str) -> VerifyContextConfig:
    from hermes_cli.kanban_run_handoff import _kanban_config
    kanban = _kanban_config()
    section = kanban.get("run_verify") if isinstance(kanban.get("run_verify"), dict) else {}
    image = str(section.get("image") or kanban.get("run_worker_image") or default_image or "").strip()
    if not image:
        raise VerifyContextError("no verification image: set kanban.run_verify.image")
    root = str(section.get("root") or default_root)
    host = str(section.get("docker_host") or "").strip() or None
    return VerifyContextConfig(image=image, root=Path(os.path.expanduser(root)).absolute(),
                               docker_host=host, network=section.get("network") is True)


# --------------------------------------------------------------------------
# The clone
# --------------------------------------------------------------------------

def _git_env(home: Path) -> dict[str, str]:
    # No GIT_* from this process (GIT_DIR would point Git at another repository), and a HOME
    # with no .gitconfig.
    return {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(home), "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"}


def host_git(clone: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    """Git on the host, against the verification clone only."""
    try:
        result = subprocess.run(["git", *_SAFE_GIT_CONFIG, *args], cwd=str(clone), env=_git_env(clone.parent),
                                capture_output=True, text=True, errors="replace", timeout=_GIT_TIMEOUT,
                                stdin=subprocess.DEVNULL, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise VerifyContextError(f"git {' '.join(args[:2])} could not run: {exc}") from exc
    if check and result.returncode != 0:
        raise VerifyContextError(f"git {' '.join(args[:2])} failed: {(result.stderr or result.stdout).strip()[-300:]}")
    return result


def make_clone(source_git_dir: os.PathLike | str, dest: os.PathLike | str, shas: Iterable[str]) -> Path:
    """A self-contained clone at ``dest`` holding ``shas`` (fetched by SHA, so a commit on a
    worktree's detached HEAD is found too), checked out at the first one."""
    dest, shas = Path(dest), [str(s) for s in shas]
    source = Path(source_git_dir)
    if not source.is_dir():
        raise VerifyContextError(f"the repository's Git metadata is missing: {source}")
    dest.mkdir(parents=True)
    host_git(dest, "init", "-q")
    host_git(dest, "-c", "uploadpack.allowAnySHA1InWant=true", "fetch", "-q", "--no-tags", str(source), *shas)
    host_git(dest, "checkout", "-q", "--detach", shas[0])
    return dest


# --------------------------------------------------------------------------
# The sealed container
# --------------------------------------------------------------------------

class SealedContainer:
    """Runs commands in fresh sealed containers that see only the clone (see the module doc).

    ``execute`` matches :data:`agent.verify.runner.CommandExecutor`."""

    def __init__(self, config: VerifyContextConfig, clone: os.PathLike | str, *, label: str) -> None:
        from tools.environments.docker import find_docker
        self.config = config
        self.clone = Path(clone)
        self.label = label
        self._docker = find_docker() or "docker"

    def __enter__(self) -> SealedContainer:
        return self

    def __exit__(self, *exc) -> None:
        return None

    def client_env(self) -> dict[str, str]:
        """The Docker client's own environment: where the daemon is, and nothing else. Every value
        the container gets is spelled out in :meth:`argv`, so this never reaches it either."""
        env = {k: os.environ[k] for k in ("PATH", "HOME") if k in os.environ}
        if self.config.docker_host:
            env["DOCKER_HOST"] = self.config.docker_host
        else:
            env.update({k: os.environ[k] for k in _DOCKER_CLIENT_VARS if k in os.environ})
        return env

    def container_env(self) -> dict[str, str]:
        # Container users rarely own bind-mounted files; Git refuses such repos without this.
        # no-tmp: ok — HOME is the container's own tmpfs, not a host path
        return {"HOME": "/tmp", "LANG": "C.UTF-8", "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "safe.directory", "GIT_CONFIG_VALUE_0": "*"}

    def argv(self, name: str, command: str, cwd: Path) -> list[str]:
        from tools.environments.docker import _build_security_args, _host_user_args
        clone = str(self.clone)
        env_args = [arg for k, v in self.container_env().items() for arg in ("-e", f"{k}={v}")]
        return [
            self._docker, "run", "--rm", "--name", name,
            "--label", f"{LABEL}=1", "--label", f"{TASK_LABEL}={self.label}",
            *_build_security_args(True), *_host_user_args(True),
            *([] if self.config.network else ["--network=none"]),
            "-v", f"{clone}:{clone}", "-v", f"{clone}/.git:{clone}/.git:ro",
            *env_args, "-w", str(cwd), "--entrypoint", "bash", self.config.image, "-c", command,
        ]

    def _remove(self, name: str) -> None:
        try:
            subprocess.run([self._docker, "rm", "-f", name], env=self.client_env(), capture_output=True,
                           timeout=60, stdin=subprocess.DEVNULL, check=False)
        except (OSError, subprocess.TimeoutExpired):
            pass

    def execute(self, command: str, cwd: os.PathLike | str, timeout: float) -> tuple[Optional[int], str, bool]:
        name = f"hermes-verify-{uuid.uuid4().hex[:10]}"
        try:
            proc = subprocess.run(self.argv(name, command, Path(cwd)), env=self.client_env(),
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace",
                                  timeout=timeout, stdin=subprocess.DEVNULL, check=False)
        except subprocess.TimeoutExpired as exc:
            self._remove(name)  # killing the client would leave the container running
            raw = exc.output
            return None, raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else (raw or ""), True
        except OSError as exc:
            raise VerifyContextError(f"docker could not run: {exc}") from exc
        if proc.returncode == _DOCKER_RUN_ERROR:
            raise VerifyContextError(f"docker run failed: {(proc.stdout or '').strip()[-500:]}")
        return proc.returncode, proc.stdout or "", False

    def preflight(self) -> None:
        """Fail closed unless the container can run and sees the clone: a VM that does not share
        the folder binds an empty one instead of erroring."""
        code, output, _ = self.execute(f"test -f {self.clone}/.git/HEAD", self.clone, 300)
        if code != 0:
            raise VerifyContextError(
                f"the verification clone is not visible inside the container (is {self.config.root} "
                f"shared with the Docker VM?) {output.strip()[-300:]}".strip())


__all__ = [
    "LABEL",
    "SealedContainer",
    "VerifyContextConfig",
    "VerifyContextError",
    "host_git",
    "load_context_config",
    "make_clone",
]
