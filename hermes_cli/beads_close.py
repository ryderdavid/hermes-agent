"""Close a Beads issue for an epic run, and read whether it is closed (hermes-agent-dkt.22, task 4.2).

Design Decision 8 of ``beads-epic-runner`` ("Releasing dependants"): once an issue's commit is
integrated and its checkout criteria passed on the integrated revision, the executor's ``close``
action closes the Beads issue, exactly once. These functions call ``bd``; the executor runs them
outside the board lock (:mod:`gateway.epic_run_beads_close`).

:func:`close_issue` reads the issue by ID first. An issue that is already closed is confirmed
without closing it again, which is how a retried or recovered close stays a single close. Otherwise
it runs ``bd close <id> --reason <reason> --actor <actor>`` and reads the issue back.

:func:`read_close` only reads. It settles a close whose outcome is unknown, for example one
interrupted by a restart: closed is ``succeeded``, still open is ``failed`` (nothing was written),
and an unreadable issue is ``unknown``.

The ``bd`` runner is the one the Beads health check and claims use
(:func:`hermes_cli.beads_health._make_bd`).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
from typing import Optional

from hermes_cli.beads_claims import _show
from hermes_cli.beads_health import DEFAULT_TIMEOUT, Runner, _Bd, _error_text, _make_bd

CLOSED = "closed"
# A deleted issue: nothing to close, and the run must not recreate or close it.
_GONE = frozenset({"tombstone"})


@dataclass(frozen=True)
class CloseResult:
    outcome: str
    issue_id: str
    status: Optional[str] = None
    close_reason: Optional[str] = None
    # True when the issue was already closed and bd was not asked to close it.
    found_existing: bool = False
    error: Optional[str] = None

    @property
    def closed(self) -> bool:
        return self.outcome == "succeeded"

    def to_dict(self) -> dict:
        return {**asdict(self), "closed": self.closed}

    @property
    def summary(self) -> str:
        if self.closed:
            return f"{self.issue_id} is closed in Beads"
        return self.error or f"{self.issue_id} is {self.status or 'not closed'} in Beads"


def _read(bd: _Bd, issue_id: str) -> CloseResult:
    issue, err = _show(bd, issue_id)
    if issue is None:
        return CloseResult("unknown", issue_id, error=err)
    status = issue.get("status")
    reason = issue.get("close_reason") or None
    if status == CLOSED:
        return CloseResult("succeeded", issue_id, status=status, close_reason=reason, found_existing=True)
    if status in _GONE:
        return CloseResult("failed", issue_id, status=status, error=f"{issue_id} is {status} in Beads")
    return CloseResult("failed", issue_id, status=status, error=f"{issue_id} is {status} in Beads, not closed")


def read_close(repo: str, issue_id: str, *, bd: Optional[str] = None, env: Optional[dict] = None,
               timeout: float = DEFAULT_TIMEOUT, runner: Optional[Runner] = None) -> CloseResult:
    """Whether ``issue_id`` is closed, read by ID; never writes."""
    return _read(_make_bd(repo, bd=bd, env=env, timeout=timeout, runner=runner), issue_id)


def close_issue(repo: str, issue_id: str, actor: str, reason: str, *, bd: Optional[str] = None,
                env: Optional[dict] = None, timeout: float = DEFAULT_TIMEOUT,
                runner: Optional[Runner] = None) -> CloseResult:
    """Close ``issue_id`` as ``actor`` with ``reason``, unless it is already closed."""
    runner_bd = _make_bd(repo, bd=bd, env=env, timeout=timeout, runner=runner)
    before = _read(runner_bd, issue_id)
    if before.closed or before.status in _GONE:
        return before
    if before.outcome == "unknown":
        # The issue cannot be read (missing, or bd failed): nothing was written.
        return replace(before, outcome="failed")
    proc = runner_bd.bd_run("close", issue_id, "--reason", reason, "--actor", actor, "--json")
    after = _read(runner_bd, issue_id)
    if after.closed:
        return replace(after, found_existing=False)
    if after.outcome != "unknown":
        # Readable and still open: the close did not take.
        return replace(after, error=_error_text(proc) if proc.returncode else after.error)
    return CloseResult("unknown", issue_id, error=after.error or _error_text(proc))


__all__ = ["CLOSED", "CloseResult", "close_issue", "read_close"]
