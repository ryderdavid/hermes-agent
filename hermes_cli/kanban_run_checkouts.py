"""Per-attempt checkouts for epic-run cards (beads-epic-runner Durability Decision 5).

A run card's every attempt works in its own linked worktree, made fresh when the dispatcher
claims the attempt: ``<repo>/.worktrees/run-<run>-<task>-attempt-<n>`` on branch
``wt/<task>-attempt-<n>``, where ``<n>`` is the card's own attempt number, 1 for its first attempt
(:func:`~hermes_cli.kanban_run_cards.card_attempt`; the board-wide attempt id stays internal,
hermes-agent-dkt.54), started at the run's expected head (else its base SHA). The checkout lives in
the repository like every Hermes worktree (OpenSpec in-repo-worktrees, milestone 2); the run's
snapshot and attempt folders stay under ``kanban.run_worker.run_artifacts_root``, else the board's
folder. The repository must therefore be a writable folder the run-worker's Docker VM shares
(``vm_mounts``), as its Git metadata already had to be. A checkout recorded at the old location
(``<run artifacts root>/epic-runs/<run>/checkouts/<task>-attempt-<n>``) is reused by a retried
spawn of the same attempt. The pruner and sweep never touch these trees
(:func:`hermes_cli.worktree_paths.owned_elsewhere`). A retry therefore never inherits a failed
attempt's edits, and the failed attempt's checkout is left where it was: Kanban's workspace
cleanup never removes a run card's checkout (:func:`preserve_checkout`). Ordinary cards are
unchanged: they keep one worktree across attempts and the usual cleanup.

Expected base (Decision 4, hermes-agent-dkt.14). The attempt's base is the run's expected head as
read at spawn: the integration head moves as prerequisites integrate. Before the checkout is made,
every prerequisite of the card that belongs to the same run must be integrated and its
``integrated_sha`` must be an ancestor of that base; otherwise the spawn is refused with
:class:`CheckoutNotReady`, which costs the card nothing, and it waits for the head to move. After
the checkout is made, and again when a retried spawn finds it, its repository, branch and base
are verified, and it must be clean, before the worker's first write. The base is recorded on the
card as a ``run_checkout`` event.
"""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path
from typing import Optional

from hermes_cli import kanban_db_workspace as kbw
from hermes_cli.kanban_run_worker import run_card

CHECKOUT_EVENT = "run_checkout"


class CheckoutNotReady(RuntimeError):
    """The run's expected head does not yet contain an integrated prerequisite. Nothing about the
    card ran, so the dispatcher records the refusal without charging the card."""


def attempt_names(task_id: str, number: int) -> tuple[str, str]:
    """``(worktree folder name, branch)`` of the card's attempt ``number`` (its own count, from 1)."""
    return f"{task_id}-attempt-{number}", f"wt/{task_id}-attempt-{number}"


def _git_main_tree(raw: Optional[str]) -> Optional[Path]:
    if not raw:
        return None
    path = Path(raw).expanduser()
    if not path.is_absolute() or not path.exists():
        return None
    common = kbw._git_common_dir(path)
    if common is not None and common.name == ".git":
        return common.parent.resolve()
    return kbw._git_toplevel(path)


def _repo_root(task, run_repo: Optional[str], board: Optional[str]) -> Path:
    """The main working tree the attempt worktrees hang off: from the card's checkout (the first
    attempt's repository root, later a previous attempt's worktree), the run's repo, or the
    board's default workdir."""
    for raw in (task.workspace_path, run_repo):
        if (root := _git_main_tree(raw)) is not None:
            return root
    meta = kbw._kb.read_board_metadata(board or kbw._kb.get_current_board())
    if (root := _git_main_tree((meta.get("default_workdir") or "").strip() or None)) is not None:
        return root
    raise ValueError(f"run card {task.id} has no Git repository to make its attempt checkout in")


def _start_point(repo_root: Path, card: sqlite3.Row) -> str:
    """The attempt's expected base as a commit SHA: the run's expected head, else its base SHA,
    else the repository's HEAD."""
    sha = card["expected_head"] or card["base_sha"]
    found = kbw._git(repo_root, "rev-parse", "--verify", "--quiet", f"{sha or 'HEAD'}^{{commit}}", timeout=30)
    if found.returncode != 0:
        raise ValueError(f"run head {sha} is not a commit in {repo_root}")
    return found.stdout.strip()


def prerequisites(conn: sqlite3.Connection, task_id: str, run_id: str) -> list[dict]:
    """The card's parents that are cards of the same run: ``issue_id``, ``task_id`` and
    ``integrated_sha`` (None until integrated). A requirement dropped from the required set is no
    prerequisite (hermes-agent-dkt.48). For a requirement answered "verify" (closed outside the run),
    ``integrated_sha`` is the newest revision a passing final combined check verified it on, None
    until one has (hermes-agent-dkt.50)."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_epic_runs import get_run
    from hermes_cli.kanban_run_delivery import DROPPED, VERIFY_ELSEWHERE, verified_elsewhere
    parents = kb.parent_ids(conn, task_id)
    if not parents:
        return []
    out = []
    for row in conn.execute(
        "SELECT issue_id, task_id, integrated_sha, status FROM epic_run_requirements "
        f"WHERE run_id = ? AND task_id IN ({','.join('?' * len(parents))}) AND status != ? ORDER BY id",
        (run_id, *parents, DROPPED),
    ).fetchall():
        sha = row["integrated_sha"]
        if not sha and row["status"] == VERIFY_ELSEWHERE:
            run = get_run(conn, run_id)
            sha = next(iter(verified_elsewhere(conn, run, row["issue_id"])), None) if run is not None else None
        out.append({"issue_id": row["issue_id"], "task_id": row["task_id"], "integrated_sha": sha})
    return out


def _check_prerequisites(repo_root: Path, base: str, prereqs: list[dict]) -> None:
    for req in prereqs:
        sha = req["integrated_sha"]
        if not sha:
            raise CheckoutNotReady(f"prerequisite {req['issue_id']} is not integrated yet")
        found = kbw._git(repo_root, "merge-base", "--is-ancestor", sha, base, timeout=30)
        if found.returncode == 1:
            raise CheckoutNotReady(f"expected head {base} does not contain integrated prerequisite "
                                   f"{req['issue_id']} ({sha}); waiting for the integration head to move")
        if found.returncode != 0:
            raise ValueError(f"integrated prerequisite {req['issue_id']} ({sha}) is not a commit in {repo_root}: "
                             f"{(found.stderr or found.stdout or '').strip()}")


def verify_checkout(repo_root: Path, checkout: Path, branch: str, base: str) -> None:
    """Repository, branch and base of an attempt's checkout, and that nothing is written yet.
    Raises ValueError naming the first mismatch."""
    if kbw._path_key(kbw._git_common_dir(checkout)) != kbw._path_key(kbw._git_common_dir(repo_root)):
        raise ValueError(f"attempt checkout {checkout} is not a worktree of {repo_root}")
    head_branch = kbw._git(checkout, "symbolic-ref", "--quiet", "--short", "HEAD", timeout=30).stdout.strip()
    if head_branch != branch:
        raise ValueError(f"attempt checkout {checkout} is on {head_branch or 'a detached HEAD'}, not {branch}")
    head = kbw._git(checkout, "rev-parse", "--verify", "--quiet", "HEAD", timeout=30).stdout.strip()
    if head != base:
        raise ValueError(f"attempt checkout {checkout} is at {head or 'no commit'}, not its expected base {base}")
    status = kbw._git(checkout, "status", "--porcelain", "--untracked-files=all", timeout=60)
    if status.returncode != 0 or status.stdout.strip():
        raise ValueError(f"attempt checkout {checkout} already has changes before the worker started")


def _recorded_checkout(conn: sqlite3.Connection, task_id: str, attempt: int) -> Optional[dict]:
    """The ``run_checkout`` event payload recorded for *attempt*, or None."""
    for row in conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND kind = ? ORDER BY id DESC",
        (task_id, CHECKOUT_EVENT),
    ):
        try:
            payload = json.loads(row["payload"] or "{}")
        except ValueError:
            continue
        if int(payload.get("attempt") or 0) == attempt:
            return payload
    return None


def _recorded_base(conn: sqlite3.Connection, task_id: str, attempt: int) -> Optional[str]:
    for row in conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND kind = ? ORDER BY id DESC",
        (task_id, CHECKOUT_EVENT),
    ):
        try:
            payload = json.loads(row["payload"] or "{}")
        except ValueError:
            continue
        if int(payload.get("attempt") or 0) == attempt:
            return payload.get("base")
    return None


def _record_checkout(conn: sqlite3.Connection, task_id: str, attempt: int, number: int, checkout: Path,
                     branch: str, base: str, prereqs: list[dict]) -> None:
    from hermes_cli import kanban_db as kb
    with kb.write_txn(conn):
        kb._append_event(conn, task_id, CHECKOUT_EVENT, {
            "attempt": attempt, "card_attempt": number, "checkout": str(checkout), "branch": branch, "base": base,
            "prerequisites": {r["issue_id"]: r["integrated_sha"] for r in prereqs},
        }, run_id=attempt)


def _artifacts_root(conn: sqlite3.Connection) -> Path:
    """``kanban.run_worker.run_artifacts_root``, else the folder holding *conn*'s board."""
    from hermes_cli.config import load_config_readonly
    from hermes_cli.kanban_db_connect import _main_db_file
    from hermes_cli.kanban_run_worker_sandbox import artifacts_root, load_sandbox
    db_file = _main_db_file(conn)
    if not db_file:
        raise ValueError("cannot place a run checkout for a board with no database file")
    return artifacts_root(load_sandbox(load_config_readonly()), Path(db_file).resolve().parent)


def attempt_checkout(conn: sqlite3.Connection, task, *, board: Optional[str] = None,
                     artifacts_root: Optional[os.PathLike] = None) -> Optional[tuple[Path, str]]:
    """``(checkout, branch)`` for a claimed run card's attempt, made fresh in
    ``<repo>/.worktrees/run-<run>-<folder>``; ``None`` for any other card. Re-resolving the same
    attempt (a retried spawn) returns its existing checkout, wherever it was recorded.
    *artifacts_root* is accepted for callers that still pass it; checkouts no longer live there."""
    if task.workspace_kind != "worktree" or not task.current_run_id:
        return None
    card = run_card(conn, task.id)
    if card is None:
        return None
    repo_root = _repo_root(task, card["repo"], board)
    from hermes_cli.kanban_run_cards import card_attempt
    attempt = int(task.current_run_id)
    number = card_attempt(conn, task.id, attempt) or attempt
    folder, branch = attempt_names(task.id, number)
    from hermes_cli.worktree_paths import ensure_worktrees_excluded, run_checkout_name, worktree_path
    target = worktree_path(repo_root, run_checkout_name(card["run_id"], folder))
    recorded = _recorded_checkout(conn, task.id, attempt)
    if not target.exists() and recorded and recorded.get("checkout") and Path(recorded["checkout"]).exists():
        target = Path(recorded["checkout"])  # recorded before checkouts moved into the repository
    if target.exists():
        # A retried spawn of the same attempt: the checkout it made must still be untouched.
        base = _recorded_base(conn, task.id, attempt) or _start_point(repo_root, card)
        verify_checkout(repo_root, target, branch, base)
        return target.resolve(), branch
    base = _start_point(repo_root, card)
    prereqs = prerequisites(conn, task.id, card["run_id"])
    _check_prerequisites(repo_root, base, prereqs)
    target.parent.mkdir(parents=True, exist_ok=True)
    ensure_worktrees_excluded(repo_root)  # info/exclude, not .gitignore: the main tree stays clean
    if kbw._git_branch_exists(repo_root, branch):
        args = ["worktree", "add", str(target), branch]
    else:
        args = ["worktree", "add", "-b", branch, str(target), base]
    result = kbw._git(repo_root, *args, timeout=60)
    if result.returncode != 0:
        raise RuntimeError(f"git worktree add failed for {target}: "
                           f"{(result.stderr or result.stdout or '').strip()}")
    verify_checkout(repo_root, target, branch, base)
    _record_checkout(conn, task.id, attempt, number, target.resolve(), branch, base, prereqs)
    return target.resolve(), branch


def preserve_checkout(conn: sqlite3.Connection, task_id: str) -> bool:
    """True for a run card: its checkouts are never removed by Kanban's workspace cleanup."""
    from hermes_cli.kanban_run_cards import run_membership
    try:
        return run_membership(conn, task_id) is not None
    except sqlite3.Error:
        return True  # cannot tell: keep the checkout
