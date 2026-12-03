"""The run's own integration branch, the checked-out guard and proposal-ref pruning (hermes-agent-dkt.43).

* **The integration branch.** A run integrates onto a branch it owns, ``<prefix><run id>``
  (prefix ``kanban.run_integration_prefix``, default ``epic/``), never onto the fork branch. It
  is created at confirmation from the base SHA by a create-only update, so an existing branch is
  never moved. Publication (4.2a, 4.4) publishes from it to the fork branch.
* **The checked-out guard.** ``git update-ref`` moves a branch under any worktree that has it
  checked out, and that worktree then shows the change reversed. So the run refuses, at
  confirmation and before every compare-and-swap, when the branch it would move is checked out
  in any worktree of the repository (``git worktree list``), or is being rebased or bisected
  there (Git's own rule for ``git branch -f``).
* **Proposal refs.** Each integration fetches its combined commit under
  ``refs/hermes-epic/<run>/proposals/<action id>`` before the swap; recovery by SHA reads it.
  :func:`prune_proposal_refs` deletes the ones whose integrate is settled and recorded (accepted
  on the board), keeping the one the run's head came from; at the run's end everything goes.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Iterable, Optional

DEFAULT_PREFIX = "epic/"
RUN_ID_PLACEHOLDER = "<run id>"
_PROPOSALS = "proposals"


def _git(git_dir: str, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    from hermes_cli.kanban_run_integrate import _repo_git
    return _repo_git(git_dir, *args, check=check)


def git_common_dir(repo: str) -> str:
    """The repository's shared Git directory (raises ``VerifyContextError`` when it has none)."""
    from hermes_cli.kanban_run_integrate import _git_dir
    return _git_dir({"repo": repo})


def as_ref(branch: str) -> str:
    branch = str(branch).strip()
    return branch if branch.startswith("refs/") else f"refs/heads/{branch}"


def valid_prefix(prefix: str) -> bool:
    """True when ``<prefix><run id>`` is a well-formed branch name."""
    probe = f"refs/heads/{prefix}er_00000000"
    try:
        found = subprocess.run(["git", "check-ref-format", probe], capture_output=True, timeout=30,
                               stdin=subprocess.DEVNULL, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return found.returncode == 0


def integration_branch(prefix: str, run_id: str) -> str:
    return f"{prefix}{run_id}"


# --------------------------------------------------------------------------
# The checked-out guard
# --------------------------------------------------------------------------

def _worktrees(git_dir: str) -> list[dict]:
    out = _git(git_dir, "worktree", "list", "--porcelain", "-z").stdout
    records, current = [], {}
    for field in out.split("\0"):
        if not field:
            if current:
                records.append(current)
            current = {}
            continue
        key, _, value = field.partition(" ")
        current[key] = value
    if current:
        records.append(current)
    return records


def _read(path: Path) -> str:
    try:
        return path.read_text(errors="replace").strip()
    except OSError:
        return ""


def _busy_refs(admin: Path) -> set[str]:
    """Branches a worktree is rebasing or bisecting (its HEAD is detached meanwhile)."""
    refs = {_read(admin / d / "head-name") for d in ("rebase-merge", "rebase-apply")}
    bisect = _read(admin / "BISECT_START")
    if bisect:
        refs.add(as_ref(bisect))
    return {r for r in refs if r.startswith("refs/heads/")}


def checked_out(git_dir: str) -> dict[str, str]:
    """``{full ref: worktree path}`` for every branch some worktree has checked out, or is
    rebasing or bisecting."""
    found: dict[str, str] = {}
    records = _worktrees(git_dir)
    for record in records:
        if "branch" in record and "bare" not in record:
            found.setdefault(record["branch"], record.get("worktree", "?"))
    common = Path(git_dir)
    admins = [(common, records[0].get("worktree", str(common)) if records else str(common))]
    for admin in sorted((common / "worktrees").glob("*")):
        admins.append((admin, str(Path(_read(admin / "gitdir") or admin).parent)))
    for admin, path in admins:
        for ref in _busy_refs(admin):
            found.setdefault(ref, path)
    return found


def checked_out_reason(git_dir: str, ref: str, *, what: str = "branch") -> Optional[str]:
    """A plain-words refusal when ``ref`` is checked out in a worktree, else None."""
    path = checked_out(git_dir).get(as_ref(ref))
    if path is None:
        return None
    name = as_ref(ref).removeprefix("refs/heads/")
    return (f"The {what} {name} is checked out in the worktree {path}. The run never moves a branch "
            f"that a worktree has checked out, because that checkout would then show the run's changes "
            f"reversed. Switch that worktree to another branch (or detach it), then try again.")


# --------------------------------------------------------------------------
# Creating the run's branch
# --------------------------------------------------------------------------

def create_branch(git_dir: str, ref: str, sha: str) -> None:
    """Create ``ref`` at ``sha``; fails (``VerifyContextError``) if ``ref`` already exists."""
    proc = _stdin_update(git_dir, f"create {ref} {sha}\n")
    if proc.returncode != 0:
        from hermes_cli.kanban_run_verify_context import VerifyContextError
        raise VerifyContextError(f"the integration branch {ref} could not be created: "
                                 f"{(proc.stderr or proc.stdout).strip()[-300:]}")


def remove_branch(git_dir: str, ref: str, sha: str) -> None:
    """Delete ``ref`` only while it still holds ``sha`` (undoing a rolled-back confirmation)."""
    _git(git_dir, "update-ref", "-d", ref, sha, check=False)


def _stdin_update(git_dir: str, commands: str) -> subprocess.CompletedProcess:
    from hermes_cli.kanban_run_integrate import _GIT_TIMEOUT
    from hermes_cli.kanban_run_verify_context import _SAFE_GIT_CONFIG, VerifyContextError, _git_env
    cmd = ["git", *_SAFE_GIT_CONFIG, "-c", "gc.auto=0", "-c", "maintenance.auto=false", f"--git-dir={git_dir}",
           "update-ref", "-m", "hermes epic run", "--stdin"]
    try:
        return subprocess.run(cmd, cwd=git_dir, env=_git_env(Path(git_dir)), input=commands, capture_output=True,
                              text=True, errors="replace", timeout=_GIT_TIMEOUT, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise VerifyContextError(f"git update-ref could not run in the repository: {exc}") from exc


# --------------------------------------------------------------------------
# Proposal refs
# --------------------------------------------------------------------------

def proposal_prefix(run_id: str) -> str:
    from hermes_cli.kanban_run_integrate import PROPOSAL_REF_PREFIX
    return f"{PROPOSAL_REF_PREFIX}{run_id}/{_PROPOSALS}/"


def proposal_refs(git_dir: str, run_id: str) -> dict[int, str]:
    """``{action id: ref}`` for the run's proposal refs in the repository."""
    prefix = proposal_prefix(run_id)
    out = _git(git_dir, "for-each-ref", "--format=%(refname)", prefix).stdout
    refs = {}
    for ref in out.splitlines():
        tail = ref.removeprefix(prefix)
        if tail.isdigit():
            refs[int(tail)] = ref
    return refs


def prune_proposal_refs(git_dir: str, run_id: str, settled: Optional[Iterable[int]] = None, *,
                        keep: Iterable[int] = ()) -> list[str]:
    """Delete the proposal refs of the ``settled`` integrate actions (all of the run's when
    ``settled`` is None: at the run's end), never those in ``keep``. Returns the refs deleted."""
    existing = proposal_refs(git_dir, run_id)
    wanted = set(existing) if settled is None else {int(i) for i in settled}
    doomed = sorted(existing[i] for i in wanted - {int(k) for k in keep} if i in existing)
    if not doomed:
        return []
    proc = _stdin_update(git_dir, "".join(f"delete {ref}\n" for ref in doomed))
    if proc.returncode != 0:
        from hermes_cli.kanban_run_verify_context import VerifyContextError
        raise VerifyContextError(f"proposal refs could not be pruned: {(proc.stderr or proc.stdout).strip()[-300:]}")
    return doomed


__all__ = [
    "DEFAULT_PREFIX", "RUN_ID_PLACEHOLDER", "as_ref", "checked_out", "checked_out_reason", "create_branch",
    "git_common_dir", "integration_branch", "proposal_refs", "prune_proposal_refs", "remove_branch",
    "valid_prefix",
]
