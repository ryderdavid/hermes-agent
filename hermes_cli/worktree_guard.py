"""Worktree guard: refuse shell ``git worktree add|move`` outside ``<repo>/.worktrees/`` (OpenSpec
``in-repo-worktrees``, agent shell commands).

A pre-tool hook for both harnesses. It reads the hook JSON on stdin:

- Claude Code PreToolUse: ``tool_name`` ``Bash``, folder from ``cwd``.
- Hermes ``pre_tool_call``: ``tool_name`` ``terminal``, folder from ``tool_input.workdir``, then
  ``extra.terminal_cwd``, then ``cwd``.

Exit 2 with a short stderr message blocks the command; the fix comes first, because Hermes keeps
only the first 400 characters. Exit 0 lets it run. The rule is :mod:`hermes_cli.worktree_paths`,
so the guard and Hermes's own worktree creation can't drift.

Fast path for hooks (imports only the stdlib and ``worktree_paths``, about 0.05 s)::

    <venv>/bin/python -I -m hermes_cli.worktree_guard

``-I`` keeps Python from importing code out of the command's folder. ``hermes worktree guard`` runs
the same code through the full CLI (slower start). Also: ``--show`` prints the rule, and
``--path <dir> [<name>]`` prints where a worktree made from ``<dir>`` must go.
"""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Optional, Sequence

from hermes_cli.worktree_paths import WORKTREES_DIR, owning_repo

RULE = ("Worktrees go in <repo>/.worktrees/<name>: <repo> is the checkout you work in; from inside "
        "<repo>/.worktrees/<x>, new trees go beside it in <repo>/.worktrees/.")
_VALUE_OPTS = {"-b", "-B", "--reason"}
_SEPARATORS = {"&&", "||", ";", "|", "&"}
_TOOL_NAMES = ("Bash", "terminal")  # Claude Code, Hermes


def _git() -> str:
    return shutil.which("git") or "/usr/bin/git"  # the hook's PATH may be minimal


def allowed_dir(start: Path) -> Optional[Path]:
    """``<repo>/.worktrees`` for a command run in *start*, or None outside a git checkout."""
    try:
        r = subprocess.run([_git(), "-C", str(start), "rev-parse", "--show-toplevel"],
                           capture_output=True, text=True, timeout=10, stdin=subprocess.DEVNULL, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode or not r.stdout.strip():
        return None
    return owning_repo(Path(r.stdout.strip()).resolve()) / WORKTREES_DIR


def _resolve(base: Path, raw: str) -> Path:
    return (base / os.path.expanduser(raw)).resolve()


def check(command: str, cwd: Path) -> Optional[str]:
    """A refusal message for *command* run in *cwd*, or None when it may run."""
    if "worktree" not in command:
        return None
    try:
        toks = shlex.split(command, comments=True)
    except ValueError:
        toks = command.split()
    i, cur = 0, cwd
    while i < len(toks):
        t = toks[i]
        if t == "cd" and i + 1 < len(toks):
            cur = _resolve(cur, toks[i + 1])
        if t == "git" or t.endswith("/git"):
            j, repo = i + 1, cur
            while j < len(toks) and toks[j].startswith("-"):
                if toks[j] == "-C" and j + 1 < len(toks):
                    repo = _resolve(cur, toks[j + 1])
                    j += 2
                elif toks[j] == "-c":
                    j += 2
                else:
                    j += 1
            if j + 1 < len(toks) and toks[j] == "worktree" and toks[j + 1] in ("add", "move"):
                return _check_worktree(toks, j + 1, repo)
        i += 1
    return None


def _check_worktree(toks: Sequence[str], sub_at: int, repo: Path) -> Optional[str]:
    sub, k, pos = toks[sub_at], sub_at + 1, []
    while k < len(toks) and toks[k] not in _SEPARATORS:
        if toks[k] in _VALUE_OPTS:
            k += 2
            continue
        if not toks[k].startswith("-"):
            pos.append(toks[k])
        k += 1
    target = pos[0] if sub == "add" and pos else (pos[1] if sub == "move" and len(pos) > 1 else None)
    want = allowed_dir(repo)
    if want is None:
        return None  # not a git checkout: git itself will refuse
    if target is None or "$" in target or "`" in target:
        return f"Use a literal path: git worktree add {want}/<name> -b <branch>. {RULE}"
    asked = _resolve(repo, target)
    if asked.parent != want.resolve():
        return f"Use: git worktree add {want}/<name> -b <branch> (you asked for {asked}). {RULE}"
    return None


def hook_folder(data: dict) -> str:
    tool_input = data.get("tool_input") or {}
    extra = data.get("extra") or {}
    return (tool_input.get("workdir") or extra.get("terminal_cwd") or data.get("cwd")
            or os.getcwd())


def run_hook(stdin_text: str) -> tuple[int, str]:
    """``(exit code, stderr message)`` for one hook payload."""
    try:
        data = json.loads(stdin_text)
    except ValueError:
        return 0, ""
    if not isinstance(data, dict) or data.get("tool_name") not in _TOOL_NAMES:
        return 0, ""
    command = (data.get("tool_input") or {}).get("command") or ""
    message = check(str(command), Path(os.path.expanduser(str(hook_folder(data)))))
    return (2, message) if message else (0, "")


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args[:1] == ["--show"]:
        print(RULE)
        return 0
    if args[:1] == ["--path"] and len(args) >= 2:
        d = allowed_dir(Path(args[1]).expanduser().resolve())
        if d is None:
            print("not a git repository", file=sys.stderr)
            return 1
        print(d / args[2] if len(args) > 2 else d)
        return 0
    code, message = run_hook(sys.stdin.read())
    if message:
        print(message, file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main())
