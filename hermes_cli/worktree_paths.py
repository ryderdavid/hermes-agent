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
from pathlib import Path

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
