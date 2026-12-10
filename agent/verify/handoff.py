"""Revision-bound handoff gate over the verify runner and evidence ledger.

A handoff names the exact source revision plus required and optional checks.
Required checks run through :func:`agent.verify.runner.run_verify` on a clean
checkout at that revision; the result lands in the evidence ledger, which is the
verify-on-stop guard's input, so a failed or mismatched gate keeps the turn-end
handoff blocked. Optional checks are reported as pending and never run or awaited
here: they must not delay handoff. Deterministic only; no model decides anything.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from pathlib import Path

from agent.verification_evidence import record_verify_run
from agent.verify.recipes import Recipe
from agent.verify.runner import DEFAULT_PHASE_TIMEOUT, CommandExecutor, VerifyResult, run_verify


@dataclass(frozen=True)
class HandoffContract:
    revision: str
    required: tuple[str, ...]
    optional: tuple[str, ...] = ()


@dataclass
class HandoffDecision:
    allowed: bool
    reason: str
    revision: str | None
    required: VerifyResult | None = None
    pending_optional: tuple[str, ...] = field(default_factory=tuple)


def _git_proc(root: Path, *args: str) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            ["git", *args], cwd=str(root), capture_output=True, text=True,
            stdin=subprocess.DEVNULL, timeout=30, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None


def _git(root: Path, *args: str) -> str | None:
    proc = _git_proc(root, *args)
    return proc.stdout.strip() if proc is not None and proc.returncode == 0 else None


def _revision_problem(root: Path, revision: str) -> tuple[str | None, str | None]:
    """``(head, problem)``: problem is ``None`` only for a clean tree at *revision*."""
    head = _git(root, "rev-parse", "HEAD")
    if head is None:
        return None, "not a git checkout; evidence cannot bind to a revision"
    wanted = _git(root, "rev-parse", "--verify", "--quiet", f"{revision}^{{commit}}")
    if wanted != head:
        return head, f"HEAD {head[:12]} is not the handoff revision {revision[:12]}"
    # An unreadable status is not a clean tree: fail closed rather than read it as empty.
    status = _git_proc(root, "status", "--porcelain", "--untracked-files=no")
    if status is None or status.returncode != 0:
        detail = (status.stderr.strip().splitlines() or [""])[-1] if status is not None else ""
        return head, (f"git status could not be read at {head[:12]}"
                      f"{f' ({detail})' if detail else ''}; cannot confirm a clean tree at the revision")
    if status.stdout.strip():
        return head, f"tracked changes on top of {head[:12]}; checks would not cover the exact revision"
    return head, None


def gate_handoff(
    root: str | Path, contract: HandoffContract, *, session_id: str | None = None,
    phase_timeout: float = DEFAULT_PHASE_TIMEOUT, execute: CommandExecutor | None = None,
) -> HandoffDecision:
    """Run *contract*'s required checks at its exact revision and record the outcome.

    ``execute`` runs each check outside this process (epic-run verification's sealed container);
    the revision and clean-tree reads stay here, before and after the checks."""
    root = Path(root)
    pending = tuple(contract.optional)
    command = f"handoff gate @ {contract.revision[:12]}"
    head, problem = _revision_problem(root, contract.revision)
    if problem is None and not contract.required:
        problem = "no required checks named"
    if problem is None:
        result = run_verify(
            root, Recipe(name="handoff", kind="handoff", test=list(contract.required)),
            phases=("test",), phase_timeout=phase_timeout, skip_start=True, execute=execute,
        )
        # A check that rewrites tracked files or moves HEAD invalidates its own evidence.
        _, problem = _revision_problem(root, contract.revision)
        if problem is None and not result.ok:
            failed = next(p for p in result.phases if not p.ok)
            problem = f"required check failed: `{failed.command}`\n{failed.output_tail}"
        if problem is None:
            record_verify_run(root=root, session_id=session_id, ok=True, command=command,
                              scope="targeted", output=f"required checks passed at {head}")
            return HandoffDecision(True, "required checks passed", head, result, pending)
        record_verify_run(root=root, session_id=session_id, ok=False, command=command,
                          scope="targeted", output=problem)
        return HandoffDecision(False, problem, head, result, pending)
    record_verify_run(root=root, session_id=session_id, ok=False, command=command,
                      scope="targeted", output=problem)
    return HandoffDecision(False, problem, head, None, pending)


__all__ = ["HandoffContract", "HandoffDecision", "gate_handoff"]
