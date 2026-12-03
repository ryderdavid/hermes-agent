"""Per-attempt checkouts for epic-run cards (beads-epic-runner Durability Decision 5).

A run card's every attempt works in its own linked worktree, made fresh when the dispatcher
claims the attempt: ``<repo>/.worktrees/<task>-r<attempt>`` on branch ``wt/<task>-r<attempt>``,
started at the run's expected head (else its base SHA). A retry therefore never inherits a failed
attempt's edits, and the failed attempt's checkout is left where it was: Kanban's workspace
cleanup never removes a run card's checkout (:func:`preserve_checkout`). Ordinary cards are
unchanged: they keep one worktree across attempts and the usual cleanup.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Optional

from hermes_cli import kanban_db_workspace as kbw
from hermes_cli.kanban_run_worker import run_card


def attempt_names(task_id: str, attempt: int) -> tuple[str, str]:
    """``(worktree folder name, branch)`` of one attempt's checkout."""
    return f"{task_id}-r{attempt}", f"wt/{task_id}-r{attempt}"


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
    sha = card["expected_head"] or card["base_sha"]
    if not sha:
        return "HEAD"
    found = kbw._git(repo_root, "rev-parse", "--verify", "--quiet", f"{sha}^{{commit}}", timeout=30)
    if found.returncode != 0:
        raise ValueError(f"run head {sha} is not a commit in {repo_root}")
    return found.stdout.strip()


def attempt_checkout(conn: sqlite3.Connection, task, *, board: Optional[str] = None
                     ) -> Optional[tuple[Path, str]]:
    """``(checkout, branch)`` for a claimed run card's attempt, made fresh; ``None`` for any other
    card. Re-resolving the same attempt (a retried spawn) returns its existing checkout."""
    if task.workspace_kind != "worktree" or not task.current_run_id:
        return None
    card = run_card(conn, task.id)
    if card is None:
        return None
    repo_root = _repo_root(task, card["repo"], board)
    folder, branch = attempt_names(task.id, int(task.current_run_id))
    target = repo_root / ".worktrees" / folder
    if target.exists():
        if kbw._path_key(kbw._git_common_dir(target)) == kbw._path_key(kbw._git_common_dir(repo_root)):
            return target.resolve(), branch
        raise ValueError(f"attempt checkout {target} exists and is not a worktree of {repo_root}")
    target.parent.mkdir(parents=True, exist_ok=True)
    if kbw._git_branch_exists(repo_root, branch):
        args = ["worktree", "add", str(target), branch]
    else:
        args = ["worktree", "add", "-b", branch, str(target), _start_point(repo_root, card)]
    result = kbw._git(repo_root, *args, timeout=60)
    if result.returncode != 0:
        raise RuntimeError(f"git worktree add failed for {target}: "
                           f"{(result.stderr or result.stdout or '').strip()}")
    return target.resolve(), branch


def preserve_checkout(conn: sqlite3.Connection, task_id: str) -> bool:
    """True for a run card: its checkouts are never removed by Kanban's workspace cleanup."""
    from hermes_cli.kanban_run_cards import run_membership
    try:
        return run_membership(conn, task_id) is not None
    except sqlite3.Error:
        return True  # cannot tell: keep the checkout
