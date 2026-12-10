"""Claim a Beads issue for an epic run, and read a claim back by issue ID
(hermes-agent-dkt.14, task 2.6).

Design Decision 4 of ``beads-epic-runner``: a writer is admitted only after
a ``claim`` action has claimed the issue in the authoritative rig, as the
run's actor. These functions call ``bd``; the executor runs them outside the
board lock (:mod:`gateway.epic_run_beads_claims`).

:func:`claim_issue` reads the issue by ID first. An issue this actor already
holds is confirmed without claiming it again, which is how a restart
recovers its claims. An issue someone else holds is not touched: the result
names the owner. Otherwise it runs ``bd update <id> --claim --actor <actor>``
(atomic in bd, and idempotent for the same actor) and reads the issue back.

:func:`read_claim` only reads. It settles a claim whose outcome is unknown,
for example one interrupted by a restart.

Outcomes: ``succeeded`` (the actor holds the issue), ``failed`` (it does
not, with the owner when there is one) and ``unknown`` (bd could not say,
for example a timeout during the claim).

The ``bd`` runner is the one the Beads health check uses
(:func:`hermes_cli.beads_health._make_bd`), so claims run through the same
write path the health probe proves.
"""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, replace
from typing import Optional

from hermes_cli.beads_health import DEFAULT_TIMEOUT, Runner, _Bd, _error_text, _make_bd

_CLOSED = frozenset({"closed", "tombstone"})
_TIMED_OUT = 124
_CLAIMED_BY = re.compile(r"already claimed by (.+?)\s*$")


@dataclass(frozen=True)
class ClaimResult:
    outcome: str
    issue_id: str
    actor: str
    assignee: Optional[str] = None
    status: Optional[str] = None
    # Who holds the issue when it is not this actor.
    owner: Optional[str] = None
    # True when the actor already held the issue and bd was not asked to claim it.
    found_existing: bool = False
    error: Optional[str] = None

    @property
    def claimed(self) -> bool:
        return self.outcome == "succeeded"

    def to_dict(self) -> dict:
        return {**asdict(self), "claimed": self.claimed}

    @property
    def summary(self) -> str:
        if self.claimed:
            return f"{self.issue_id} is claimed by {self.actor}"
        if self.owner:
            return f"{self.issue_id} is claimed by {self.owner}"
        return self.error or f"{self.issue_id} is not claimed by {self.actor}"


def _show(bd: _Bd, issue_id: str) -> tuple[Optional[dict], str]:
    """(issue or None, error text)."""
    data, err = bd.bd_json("show", issue_id)
    if isinstance(data, list) and data and isinstance(data[0], dict) and not err:
        return data[0], ""
    return None, err or f"bd show {issue_id} returned nothing"


def _judge(issue_id: str, actor: str, issue: dict, *, found_existing: bool) -> ClaimResult:
    assignee = (issue.get("assignee") or "").strip() or None
    status = issue.get("status")
    base = dict(issue_id=issue_id, actor=actor, assignee=assignee, status=status)
    if status in _CLOSED:
        return ClaimResult("failed", **base, error=f"{issue_id} is {status} in Beads")
    if assignee == actor:
        return ClaimResult("succeeded", **base, found_existing=found_existing)
    if assignee:
        return ClaimResult("failed", **base, owner=assignee,
                           error=f"{issue_id} is claimed by {assignee}")
    return ClaimResult("failed", **base, error=f"{issue_id} is not claimed")


def _read(bd: _Bd, issue_id: str, actor: str) -> ClaimResult:
    issue, err = _show(bd, issue_id)
    if issue is None:
        return ClaimResult("unknown", issue_id, actor, error=err)
    return _judge(issue_id, actor, issue, found_existing=True)


def read_claim(repo: str, issue_id: str, actor: str, *, bd: Optional[str] = None,
               env: Optional[dict] = None, timeout: float = DEFAULT_TIMEOUT,
               runner: Optional[Runner] = None) -> ClaimResult:
    """Who holds ``issue_id``, read by ID; never writes."""
    return _read(_make_bd(repo, bd=bd, env=env, timeout=timeout, runner=runner), issue_id, actor)


def claim_issue(repo: str, issue_id: str, actor: str, *, bd: Optional[str] = None,
                env: Optional[dict] = None, timeout: float = DEFAULT_TIMEOUT,
                runner: Optional[Runner] = None) -> ClaimResult:
    """Claim ``issue_id`` as ``actor`` unless someone already holds it."""
    runner_bd = _make_bd(repo, bd=bd, env=env, timeout=timeout, runner=runner)
    before = _read(runner_bd, issue_id, actor)
    if before.claimed or before.owner or before.status in _CLOSED:
        return before
    if before.outcome == "unknown":
        # The issue cannot be read (missing, or bd failed): nothing was written.
        return ClaimResult("failed", issue_id, actor, error=before.error)

    proc = runner_bd.bd_run("update", issue_id, "--claim", "--actor", actor, "--json")
    after = _read(runner_bd, issue_id, actor)
    if after.claimed:
        return replace(after, found_existing=False)
    if after.owner:
        return after
    if after.outcome != "unknown":
        # Readable, unclaimed and not owned: the claim did not take.
        return replace(after, error=_error_text(proc) if proc.returncode else after.error)
    # The issue cannot be read back: say what bd said, or that the outcome is unknown.
    match = _CLAIMED_BY.search(_error_text(proc)) if proc.returncode not in (0, _TIMED_OUT) else None
    if match:
        owner = match.group(1).strip()
        return ClaimResult("failed", issue_id, actor, owner=owner, error=f"{issue_id} is claimed by {owner}")
    return ClaimResult("unknown", issue_id, actor, error=after.error or _error_text(proc))


__all__ = ["ClaimResult", "claim_issue", "read_claim"]
