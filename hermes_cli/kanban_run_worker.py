"""The run-worker boundary for epic-run cards (beads-epic-runner Decisions 5, 6 and 15).

Only run cards (a task named by an open run's ``epic_run_requirements.task_id``)
change; ordinary cards keep their profile's terminal and toolsets.

For each attempt of a run card :func:`prepare_boundary` records, before the
worker starts, where everything is, and :func:`apply_to_policy` pins the
attempt's session to it:

* a fresh Docker container (non-persistent, never reused across processes), on the Docker
  daemon ``kanban.run_worker`` names and labelled ``hermes-epic-runner=1``
  (:mod:`hermes_cli.kanban_run_worker_sandbox`);
* the checkout mounted writable at its own path;
* the snapshot, the repository's Git metadata and the attempt's web cache
  mounted read-only at their own paths, so ``git status`` / ``git diff`` work;
* no credential, skills or cache mounts and no env passthrough (``sealed``),
  no operator extra args, and no board mount;
* the toolsets pinned to terminal, file, web and the run handoff
  (:mod:`tools.run_worker_policy` refuses everything else at dispatch).

The provider client stays in the host Hermes process. :func:`runner_commit`
is the runner's commit after the worker exits (workers never commit); the run
handoff (:mod:`hermes_cli.kanban_run_handoff`) drives it.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Optional

from hermes_cli.kanban_epic_snapshot import get_snapshot, run_dir, verify_snapshot
from hermes_cli.kanban_run_worker_sandbox import (LABEL_KEY, LABEL_VALUE, artifacts_hint, load_sandbox,
                                                  repository_hint)

HANDOFF_TRAILER = "Hermes-Run-Handoff"
_RUNNER_NAME = "Hermes epic runner"
_RUNNER_EMAIL = "hermes-runner@localhost"
# Git reads these from config the worker cannot reach (the Git metadata is mounted read-only),
# and the runner still pins them off: a commit on the host must never run checkout-controlled code.
_SAFE_GIT_CONFIG = ("-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
                    "-c", "commit.gpgSign=false")


class RunWorkerError(RuntimeError):
    pass


class NestedRepositoryError(RunWorkerError):
    """The checkout holds a nested Git repository (a gitlink); the runner never commits one."""


@dataclass(frozen=True)
class RunWorkerBoundary:
    run_id: str
    task_id: str
    attempt: int
    checkout: str
    git_dir: str
    git_common_dir: str
    snapshot: str
    snapshot_digest: str
    attempt_dir: str
    web_cache: str
    image: str
    # The goal's never list (``epic_runs.terms["never"]``): commands the worker may never run.
    never: tuple[str, ...] = ()
    # The Docker daemon the container runs on (``kanban.run_worker.docker_host`` / ``docker_context``).
    docker_host: str = ""
    docker_context: str = ""

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RunWorkerBoundary:
        fields = {k: data[k] for k in cls.__dataclass_fields__ if k in data}
        fields["never"] = tuple(fields.get("never") or ())
        return cls(**fields)


def run_card(conn: sqlite3.Connection, task_id: str) -> Optional[sqlite3.Row]:
    """The open run and requirement this task delivers, or ``None`` for an ordinary card."""
    from hermes_cli.kanban_epic_runs import OPEN_RUN_STATUSES
    try:
        return conn.execute(
            "SELECT q.run_id, q.issue_id, r.base_sha, r.expected_head, r.repo, r.terms "
            "FROM epic_run_requirements q "
            "JOIN epic_runs r ON r.id = q.run_id WHERE q.task_id = ? AND r.status IN (?, ?) "
            "ORDER BY q.id DESC LIMIT 1",
            (task_id, *OPEN_RUN_STATUSES),
        ).fetchone()
    except sqlite3.OperationalError:  # a board created before the run tables existed
        return None


def never_list(terms: Optional[str]) -> tuple[str, ...]:
    """The goal's never list from a run's confirmed terms (``{"never": ["<command>", ...]}``)."""
    try:
        data = json.loads(terms) if terms else {}
    except ValueError:
        return ()
    never = data.get("never") if isinstance(data, dict) else None
    if not isinstance(never, list):
        return ()
    return tuple(x.strip() for x in never if isinstance(x, str) and x.strip())


def attempt_dir(board_root: os.PathLike | str, run_id: str, task_id: str, number: int) -> Path:
    """*board_root* is the run artifacts root (``kanban.run_worker.run_artifacts_root``, else the
    board's folder: :func:`hermes_cli.kanban_run_worker_sandbox.artifacts_root`). *number* is the
    card's own attempt number, from 1 (hermes-agent-dkt.54), as its checkout is named."""
    return run_dir(board_root, run_id) / "attempts" / f"{task_id}-attempt-{number}"


def _git_path(checkout: Path, flag: str) -> str:
    result = subprocess.run(["git", "-C", str(checkout), "rev-parse", flag],
                            capture_output=True, text=True, timeout=30, check=False)
    if result.returncode != 0:
        raise RunWorkerError(f"checkout is not a Git work tree: {checkout}: {result.stderr.strip()}")
    path = Path(result.stdout.strip())
    return str((path if path.is_absolute() else checkout / path).resolve())


def prepare_boundary(
    conn: sqlite3.Connection, *, board_root: os.PathLike | str, task_id: str, attempt: int,
    checkout: os.PathLike | str, image: str,
) -> RunWorkerBoundary:
    """Record the attempt's boundary before its worker starts. Fails closed when the task is
    not a run card, the run has no snapshot, or the snapshot no longer matches its digest.
    *board_root* is the run artifacts root, which holds the attempt folder."""
    card = run_card(conn, task_id)
    if card is None:
        raise RunWorkerError(f"task {task_id} is not a card of an open epic run")
    snapshot = get_snapshot(conn, card["run_id"])
    if snapshot is None:
        raise RunWorkerError(f"run {card['run_id']} has no frozen snapshot")
    if not verify_snapshot(snapshot):
        raise RunWorkerError(f"run {card['run_id']} snapshot no longer matches its digest")
    checkout = Path(os.path.abspath(checkout))  # as the card names it: the session policy's cwd
    from hermes_cli.kanban_run_cards import card_attempt
    folder = attempt_dir(board_root, card["run_id"], task_id, card_attempt(conn, task_id, attempt) or attempt)
    web_cache = folder / "web-cache"
    web_cache.mkdir(parents=True, exist_ok=True)
    return RunWorkerBoundary(
        run_id=card["run_id"], task_id=task_id, attempt=attempt, checkout=str(checkout),
        git_dir=_git_path(checkout, "--absolute-git-dir"),
        git_common_dir=_git_path(checkout, "--git-common-dir"),
        snapshot=str(snapshot.path), snapshot_digest=snapshot.digest,
        attempt_dir=str(folder), web_cache=str(web_cache), image=image,
        never=never_list(card["terms"]),
    )


def _inside(child: str, parent: str) -> bool:
    return Path(parent) in Path(child).parents


def docker_volumes(boundary: RunWorkerBoundary) -> list[str]:
    """Bind mounts, each at its host path. Read-only mounts nested in the checkout (a main
    working tree's ``.git``) shadow the writable checkout there."""
    volumes = [f"{boundary.checkout}:{boundary.checkout}"]
    read_only = [boundary.git_common_dir, boundary.snapshot, boundary.web_cache]
    if boundary.git_dir != boundary.git_common_dir and not _inside(boundary.git_dir, boundary.git_common_dir):
        read_only.append(boundary.git_dir)
    for path in read_only:
        volumes.append(f"{path}:{path}:ro")
    return volumes


def terminal_scope(boundary: RunWorkerBoundary, base: Optional[dict[str, str]] = None) -> dict[str, str]:
    """The attempt's complete ``TERMINAL_*`` policy: *base* (the profile's frozen policy, for
    timeouts and resource limits) with every setting the boundary depends on forced."""
    scope = {k: v for k, v in (base or {}).items() if k.startswith("TERMINAL_")}
    scope.update({
        "TERMINAL_ENV": "docker",
        "TERMINAL_CWD": boundary.checkout,
        "TERMINAL_DOCKER_IMAGE": boundary.image,
        "TERMINAL_DOCKER_IMAGE_PINNED": "1",
        "TERMINAL_CONTAINER_PERSISTENT": "false",
        "TERMINAL_DOCKER_PERSIST_ACROSS_PROCESSES": "false",
        "TERMINAL_DOCKER_SHARED_CONTAINER_KEY": "",
        "TERMINAL_DOCKER_MOUNT_CWD_TO_WORKSPACE": "true",
        "TERMINAL_DOCKER_VOLUMES": json.dumps(docker_volumes(boundary)),
        "TERMINAL_DOCKER_FORWARD_ENV": "[]",
        "TERMINAL_DOCKER_EXTRA_ARGS": "[]",
        # Container users rarely own bind-mounted files; Git refuses such repos without this.
        "TERMINAL_DOCKER_ENV": json.dumps({"GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "safe.directory",
                                           "GIT_CONFIG_VALUE_0": "*"}),
        "TERMINAL_DOCKER_RUN_AS_HOST_USER": "true",
        "TERMINAL_DOCKER_SEALED": "true",
        "TERMINAL_DOCKER_REQUIRED_PATHS": json.dumps(required_paths(boundary)),
        "TERMINAL_DOCKER_HOST": boundary.docker_host,
        "TERMINAL_DOCKER_CONTEXT": boundary.docker_context,
        "TERMINAL_DOCKER_LABELS": json.dumps({LABEL_KEY: LABEL_VALUE}),
    })
    return scope


def required_paths(boundary: RunWorkerBoundary) -> list[dict[str, str]]:
    """Paths the container must see (fail closed otherwise), each naming the config key to change.
    The checkout lives in the repository (``<repo>/.worktrees``, OpenSpec in-repo-worktrees) and
    the Git dir in its metadata; the snapshot and web cache live under the run artifacts root. A
    checkout recorded under the artifacts root before that move keeps the artifacts hint."""
    artifacts, repository = artifacts_hint(), repository_hint()
    from hermes_cli.worktree_paths import is_managed_worktree
    checkout_hint = repository if is_managed_worktree(boundary.checkout) else artifacts
    return [{"path": str(Path(boundary.checkout) / ".git"), "hint": checkout_hint},
            {"path": boundary.git_dir, "hint": repository},
            {"path": boundary.snapshot, "hint": artifacts},
            {"path": boundary.web_cache, "hint": artifacts}]


def worker_env(boundary: RunWorkerBoundary) -> dict[str, str]:
    """Process env the run card's worker interpreter binds (``bind_worker_context``)."""
    from tools.run_worker_denies import NEVER_ENV
    from tools.run_worker_policy import (RUN_WORKER_ATTEMPT_DIR_ENV, RUN_WORKER_BOUNDARY_ENV,
                                         RUN_WORKER_ENV, RUN_WORKER_WEB_CACHE_ENV)
    from agent.transports.antigravity_host_seal import seal_env
    # The boundary rides along so the run handoff can save it on the board with the request:
    # the runner commits with the Git dirs recorded before the worker ran (hermes-agent-dkt.17).
    # The Antigravity plugin starts ``agy`` only through the attempt's sealed launcher
    # (hermes-agent-dkt.31): ``agy`` can run native tools, so it is confined to the checkout.
    return {RUN_WORKER_ENV: "1", RUN_WORKER_ATTEMPT_DIR_ENV: boundary.attempt_dir,
            RUN_WORKER_WEB_CACHE_ENV: boundary.web_cache,
            RUN_WORKER_BOUNDARY_ENV: json.dumps(boundary.as_dict(), sort_keys=True),
            NEVER_ENV: json.dumps(list(boundary.never)), **seal_env(boundary)}


def run_worker_image(config: Optional[dict], base_scope: dict[str, str]) -> str:
    """``kanban.run_worker.image`` (or the older ``kanban.run_worker_image``) when set, else the
    profile's Docker image."""
    image = load_sandbox(config).image
    if image:
        return image
    from hermes_cli.config_defaults import DEFAULT_SANDBOX_IMAGE
    return base_scope.get("TERMINAL_DOCKER_IMAGE") or DEFAULT_SANDBOX_IMAGE


def with_sandbox(boundary: RunWorkerBoundary, config: Optional[dict], base_scope: dict[str, str]
                 ) -> RunWorkerBoundary:
    """*boundary* on the configured Docker daemon and image (``kanban.run_worker``)."""
    sandbox = load_sandbox(config)
    return replace(boundary, image=run_worker_image(config, base_scope),
                   docker_host=sandbox.docker_host, docker_context=sandbox.docker_context)


def apply_to_policy(policy, boundary: RunWorkerBoundary):
    """The card session's policy pinned to the boundary: the run-worker toolsets and terminal."""
    from tools.run_worker_policy import RUN_WORKER_TOOLSETS
    if os.path.abspath(policy.cwd) != boundary.checkout:
        raise RunWorkerError(f"session cwd {policy.cwd} is not the attempt's checkout {boundary.checkout}")
    base = json.loads(policy.terminal_json or "{}")
    scope = terminal_scope(boundary, base)
    scope["TERMINAL_CWD"] = policy.cwd
    return replace(policy, toolsets=tuple(RUN_WORKER_TOOLSETS), terminal_json=json.dumps(scope, sort_keys=True))


# --------------------------------------------------------------------------
# The runner's commit
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class RunnerCommit:
    sha: str
    created: bool
    changed_paths: tuple[str, ...]


def _git(boundary: RunWorkerBoundary, *args: str, env: Optional[dict] = None) -> subprocess.CompletedProcess:
    # GIT_DIR / GIT_WORK_TREE come from the boundary recorded before the worker ran, never from
    # the checkout's ``.git`` file, which the worker could rewrite.
    full_env = {**os.environ, "GIT_DIR": boundary.git_dir, "GIT_WORK_TREE": boundary.checkout,
                "GIT_TERMINAL_PROMPT": "0", **(env or {})}
    full_env.pop("GIT_INDEX_FILE", None)
    return subprocess.run(["git", *_SAFE_GIT_CONFIG, *args], cwd=boundary.checkout, env=full_env,
                          capture_output=True, text=True, timeout=120, check=False)


def _git_ok(boundary: RunWorkerBoundary, *args: str, env: Optional[dict] = None) -> str:
    result = _git(boundary, *args, env=env)
    if result.returncode != 0:
        raise RunWorkerError(f"git {' '.join(args)} failed: {(result.stderr or result.stdout).strip()}")
    return result.stdout


def _staged_gitlinks(boundary: RunWorkerBoundary) -> list[str]:
    """Paths the index would commit as a nested repository (mode 160000)."""
    out = _git_ok(boundary, "diff", "--cached", "--raw", "--no-renames", "-z")
    fields = [f for f in out.split("\0") if f]
    nested = []
    for meta, path in zip(fields[::2], fields[1::2]):
        modes = meta.lstrip(":").split()[:2]
        if "160000" in modes:
            nested.append(path)
    return nested


def _changed_paths(boundary: RunWorkerBoundary, sha: str) -> tuple[str, ...]:
    out = _git_ok(boundary, "diff-tree", "--root", "--no-commit-id", "--name-only", "-r", "-z", sha)
    return tuple(p for p in out.split("\0") if p)


def runner_commit(
    boundary: RunWorkerBoundary, *, handoff_id: str, message: str, recorded_sha: Optional[str] = None,
) -> RunnerCommit:
    """Commit the checkout's changes after the worker exits and return the SHA.

    Idempotent: with ``recorded_sha`` (saved on the handoff request) that is the checkout's HEAD,
    no second commit is made. Without one, a HEAD already carrying this handoff's trailer (a
    restart between the commit and recording its SHA) is returned instead of committing again.
    A commit with no changes is still made, so every handoff names a runner commit.
    """
    head = _git_ok(boundary, "rev-parse", "HEAD").strip()
    if recorded_sha:
        if head != recorded_sha:
            raise RunWorkerError(f"recorded runner commit {recorded_sha} is not the checkout's HEAD ({head})")
        return RunnerCommit(head, False, _changed_paths(boundary, head))
    trailer = _git_ok(boundary, "log", "-1", f"--format=%(trailers:key={HANDOFF_TRAILER},valueonly)", head)
    if trailer.strip() == handoff_id:
        return RunnerCommit(head, False, _changed_paths(boundary, head))
    _git_ok(boundary, "add", "--all", "--", ".")
    nested = _staged_gitlinks(boundary)
    if nested:
        _git(boundary, "reset", "-q")
        raise NestedRepositoryError(f"the checkout holds a nested Git repository: {', '.join(nested)}")
    name = _git(boundary, "config", "user.name").stdout.strip() or _RUNNER_NAME
    email = _git(boundary, "config", "user.email").stdout.strip() or _RUNNER_EMAIL
    identity = {"GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email,
                "GIT_COMMITTER_NAME": name, "GIT_COMMITTER_EMAIL": email}
    _git_ok(boundary, "commit", "--no-verify", "--allow-empty", "-q",
            "-m", message, "-m", f"{HANDOFF_TRAILER}: {handoff_id}", env=identity)
    sha = _git_ok(boundary, "rev-parse", "HEAD").strip()
    return RunnerCommit(sha, True, _changed_paths(boundary, sha))
