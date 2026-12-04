"""The ``close`` action kind for the epic-run executor (hermes-agent-dkt.22, task 4.2).

Closes a run's integrated issue in Beads, as the run's actor, outside the board lock
(:func:`hermes_cli.beads_close.close_issue`), with a reason citing the integrated SHA. An issue
that is already closed is confirmed by reading it by ID, not closed again.

A close whose outcome is unknown (for example one interrupted by a restart) is settled by the
observer: it reads the issue's status by ID. Closed settles it as succeeded; still open settles it
as failed, and the run reserves the next round. Either way bd closes the issue at most once.
"""

from __future__ import annotations

from typing import Callable, Optional

from gateway.epic_run_executor import (
    DEFAULT_OBSERVERS,
    DEFAULT_REGISTRY,
    ActionKindRegistry,
    ActionOutcome,
    ExecutorAction,
    Observation,
    ObservedAction,
    ObserverRegistry,
)
from hermes_cli import beads_close
from hermes_cli import kanban_run_release as board_side


def make_handler(**bd_options) -> Callable[[ExecutorAction], ActionOutcome]:
    """The ``close`` handler. ``bd_options`` (``bd``, ``env``, ``timeout``, ``runner``) go to the
    ``bd`` runner."""
    def close(action: ExecutorAction) -> ActionOutcome:
        inputs = action.inputs
        repo, issue_id, actor, reason = (inputs.get("repo_path"), inputs.get("issue_id"),
                                         inputs.get("actor"), inputs.get("reason"))
        if not (repo and issue_id and actor and reason):
            return ActionOutcome("failed", reason="the close names no repository, issue, actor or reason")
        seen = beads_close.close_issue(str(repo), str(issue_id), str(actor), str(reason), **bd_options)
        return ActionOutcome(seen.outcome, seen.to_dict(), reason=None if seen.closed else seen.summary)
    return close


def make_observer(**bd_options) -> Callable[[ObservedAction], Observation]:
    """Settles an unknown close by reading the issue's status by ID."""
    def observe(target: ObservedAction) -> Observation:
        repo, issue_id = target.inputs.get("repo_path"), target.inputs.get("issue_id")
        if not (repo and issue_id):
            return Observation("pending", reason="the close names no repository or issue")
        seen = beads_close.read_close(str(repo), str(issue_id), **bd_options)
        if seen.outcome == "unknown":
            return Observation("pending", seen.to_dict(), reason=seen.summary)
        return Observation(seen.outcome, seen.to_dict(), reason=seen.summary)
    return observe


def install(
    *, registry: Optional[ActionKindRegistry] = None, observers: Optional[ObserverRegistry] = None,
    **bd_options,
) -> None:
    """Register the ``close`` handler, its observer and the board side (release phase, close rule,
    integrated hook)."""
    (DEFAULT_REGISTRY if registry is None else registry).register("close", make_handler(**bd_options))
    (DEFAULT_OBSERVERS if observers is None else observers).register("close", make_observer(**bd_options))
    board_side.install()
