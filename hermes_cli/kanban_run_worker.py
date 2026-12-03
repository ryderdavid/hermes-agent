"""The run-worker boundary for epic-run cards (beads-epic-runner Decisions 5, 6 and 15).

Only run cards (a task named by an open run's ``epic_run_requirements.task_id``)
change; ordinary cards keep their profile's terminal and toolsets.

For each attempt of a run card :func:`prepare_boundary` records, before the
worker starts, where everything is, and :func:`apply_to_policy` pins the
attempt's session to it:

* a fresh Docker container (non-persistent, never reused across processes);
* the checkout mounted writable at its own path;
* the snapshot, the repository's Git metadata and the attempt's web cache
  mounted read-only at their own paths, so ``git status`` / ``git diff`` work;
* no credential, skills or cache mounts and no env passthrough (``sealed``),
  no operator extra args, and no board mount;
* the toolsets pinned to terminal, file, web and the run handoff
  (:mod:`tools.run_worker_policy` refuses everything else at dispatch).

The provider client stays in the host Hermes process. :func:`runner_commit`
is the runner's commit after the worker exits (workers never commit).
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

HANDOFF_TRAILER = "Hermes-Run-Handoff"
_RUNNER_NAME = "Hermes epic runner"
_RUNNER_EMAIL = "hermes-runner@localhost"
# Git reads these from config the worker cannot reach (the Git metadata is mounted read-only),
# and the runner still pins them off: a commit on the host must never run checkout-controlled code.
_SAFE_GIT_CONFIG = ("-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false",
                    "-c", "commit.gpgSign=false")


class RunWorkerError(RuntimeError):
    pass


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


def attempt_dir(board_root: os.PathLike | str, run_id: str, task_id: str, attempt: int) -> Path:
    return run_dir(board_root, run_id) / "attempts" / f"{task_id}-r{attempt}"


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
    not a run card, the run has no snapshot, or the snapshot no longer matches its digest."""
    card = run_card(conn, task_id)
    if card is None:
        raise RunWorkerError(f"task {task_id} is not a card of an open epic run")
    snapshot = get_snapshot(conn, card["run_id"])
    if snapshot is None:
        raise RunWorkerError(f"run {card['run_id']} has no frozen snapshot")
    if not verify_snapshot(snapshot):
        raise RunWorkerError(f"run {card['run_id']} snapshot no longer matches its digest")
    checkout = Path(os.path.abspath(checkout))  # as the card names it: the session policy's cwd
    folder = attempt_dir(board_root, card["run_id"], task_id, attempt)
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
        "TERMINAL_DOCKER_REQUIRED_PATHS": json.dumps(
            [str(Path(boundary.checkout) / ".git"), boundary.git_dir, boundary.snapshot, boundary.web_cache]),
    })
    return scope


def worker_env(boundary: RunWorkerBoundary) -> dict[str, str]:
    """Process env the run card's worker interpreter binds (``bind_worker_context``)."""
    from tools.run_worker_denies import NEVER_ENV
    from tools.run_worker_policy import (RUN_WORKER_ATTEMPT_DIR_ENV, RUN_WORKER_ENV,
                                         RUN_WORKER_WEB_CACHE_ENV)
    return {RUN_WORKER_ENV: "1", RUN_WORKER_ATTEMPT_DIR_ENV: boundary.attempt_dir,
            RUN_WORKER_WEB_CACHE_ENV: boundary.web_cache, NEVER_ENV: json.dumps(list(boundary.never))}


def run_worker_image(config: Optional[dict], base_scope: dict[str, str]) -> str:
    """``kanban.run_worker_image`` when set, else the profile's Docker image."""
    kanban = config.get("kanban") if isinstance(config, dict) else None
    image = kanban.get("run_worker_image") if isinstance(kanban, dict) else None
    if isinstance(image, str) and image.strip():
        return image.strip()
    from hermes_cli.config_defaults import DEFAULT_SANDBOX_IMAGE
    return base_scope.get("TERMINAL_DOCKER_IMAGE") or DEFAULT_SANDBOX_IMAGE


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
    name = _git(boundary, "config", "user.name").stdout.strip() or _RUNNER_NAME
    email = _git(boundary, "config", "user.email").stdout.strip() or _RUNNER_EMAIL
    identity = {"GIT_AUTHOR_NAME": name, "GIT_AUTHOR_EMAIL": email,
                "GIT_COMMITTER_NAME": name, "GIT_COMMITTER_EMAIL": email}
    _git_ok(boundary, "commit", "--no-verify", "--allow-empty", "-q",
            "-m", message, "-m", f"{HANDOFF_TRAILER}: {handoff_id}", env=identity)
    sha = _git_ok(boundary, "rev-parse", "HEAD").strip()
    return RunnerCommit(sha, True, _changed_paths(boundary, sha))


def finish_run_handoff(boundary: RunWorkerBoundary) -> dict[str, Any]:
    """After the worker exits: commit its changes, record the SHA on the saved request, and
    return the handoff, which names that commit. Placeholder storage (the attempt folder) until
    bead 3.2 moves the request onto the board; running it twice makes one commit."""
    from tools.epic_run_handoff_tool import REQUEST_FILE
    path = Path(boundary.attempt_dir) / REQUEST_FILE
    if not path.exists():
        raise RunWorkerError(f"attempt {boundary.task_id}-r{boundary.attempt} requested no run handoff")
    request = json.loads(path.read_text())
    commit = runner_commit(
        boundary, handoff_id=request["handoff_id"], recorded_sha=request.get("candidate_commit"),
        message=f"{boundary.task_id}: run handoff {request['handoff_id']}\n\n{request.get('summary', '')}".strip())
    if request.get("candidate_commit") != commit.sha:
        request["candidate_commit"] = commit.sha
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(request, indent=2, sort_keys=True))
        os.replace(tmp, path)
    return {**request, "changed_paths": list(commit.changed_paths), "run_id": boundary.run_id,
            "task_id": boundary.task_id, "attempt": boundary.attempt}
