"""Where Hermes puts git worktrees (OpenSpec change ``in-repo-worktrees``).

The rule: every worktree Hermes creates for a repository goes in ``<repo>/.worktrees/<name>``.

``<repo>`` is the checkout being worked in (``git rev-parse --show-toplevel``). When that checkout is
itself a Hermes worktree (it sits directly in a ``.worktrees`` folder), ``<repo>`` is the checkout
that owns it, so trees never nest: making a tree from ``~/Code/proj/.worktrees/a`` gives
``~/Code/proj/.worktrees/b``, not ``~/Code/proj/.worktrees/a/.worktrees/b``.

Every creation site builds its path with :func:`worktree_path`; ``tests/hermes_cli/
test_worktree_paths.py`` fails when code elsewhere joins ``".worktrees"`` itself. Claude Code's
``worktree-guard`` hook applies the same rule to shell ``git worktree add`` commands.

Pure path logic: no git calls, nothing created.
"""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Optional

#: Name of the per-repository folder that holds Hermes-made worktrees.
WORKTREES_DIR = ".worktrees"


def owning_repo(checkout: str | os.PathLike) -> Path:
    """*checkout*, or the checkout that owns it when it sits directly in a ``.worktrees`` folder."""
    path = Path(checkout)
    return path.parent.parent if path.parent.name == WORKTREES_DIR else path


def worktrees_dir(checkout: str | os.PathLike) -> Path:
    """``<repo>/.worktrees`` for *checkout* (see :func:`owning_repo`)."""
    return owning_repo(checkout) / WORKTREES_DIR


def worktree_path(checkout: str | os.PathLike, name: str) -> Path:
    """The one place a new worktree named *name* may go: ``<repo>/.worktrees/<name>``."""
    if not name or name in (".", "..") or "/" in name or "\\" in name:
        raise ValueError(f"worktree name must be a single folder name: {name!r}")
    return worktrees_dir(checkout) / name


def is_managed_worktree(path: str | os.PathLike) -> bool:
    """True when *path* has the shape of a Hermes worktree: ``<repo>/.worktrees/<name>``."""
    p = Path(path)
    return p.parent.name == WORKTREES_DIR and p.name not in ("", ".", "..")


# ── Trees another lifecycle owns: the pruner, sweep and ``hermes worktree prune`` never touch them ──

#: Kanban task trees (``t_<hex>``): removed by the Kanban gc.
KANBAN_TREE_RE = re.compile(r"^t_[0-9a-f]+$")
#: Epic-run attempt checkouts (``run-<run-id>-<task>-attempt-<n>``): kept or removed by the run's
#: closeout, never by age (OpenSpec in-repo-worktrees, milestone 2).
RUN_CHECKOUT_RE = re.compile(r"^run-.+-attempt-[0-9]+$")


def run_checkout_name(run_id: str, folder: str) -> str:
    """Folder name of an epic-run attempt checkout in ``<repo>/.worktrees``."""
    return f"run-{run_id}-{folder}"


def owned_elsewhere(name: str) -> Optional[str]:
    """Why the tree named *name* belongs to another lifecycle, or None when the pruner may judge it."""
    if KANBAN_TREE_RE.match(name):
        return "kanban task tree (owned by kanban gc)"
    if RUN_CHECKOUT_RE.match(name):
        return "epic-run checkout (owned by the run's closeout)"
    if name == "dev-channel" or name.startswith(("sb-", "sb-promote-", "sb-rollback-")):
        return "self-build tree (owned by gateway/selfbuild)"
    return None


def ensure_worktrees_excluded(repo: str | os.PathLike) -> None:
    """Keep ``.worktrees/`` out of ``git status`` through the repository's ``info/exclude``.

    Unlike ``.gitignore`` this leaves no tracked change, so a run's main tree stays clean.
    Fail-soft: a repository that already ignores the folder, or can't be read, is left alone."""
    root = owning_repo(repo)
    try:
        ignored = subprocess.run(["git", "-C", str(root), "check-ignore", "-q", f"{WORKTREES_DIR}/x"],
                                 capture_output=True, timeout=10, stdin=subprocess.DEVNULL, check=False)
        if ignored.returncode == 0:
            return
        common = subprocess.run(["git", "-C", str(root), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                                capture_output=True, text=True, timeout=10, stdin=subprocess.DEVNULL, check=False)
        if common.returncode != 0 or not common.stdout.strip():
            return
        exclude = Path(common.stdout.strip()) / "info" / "exclude"
        exclude.parent.mkdir(parents=True, exist_ok=True)
        text = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
        if f"{WORKTREES_DIR}/" not in text.splitlines():
            with open(exclude, "a", encoding="utf-8") as f:
                f.write(("" if not text or text.endswith("\n") else "\n") + f"{WORKTREES_DIR}/\n")
    except (OSError, subprocess.SubprocessError):
        pass
