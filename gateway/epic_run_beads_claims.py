"""The ``claim`` action kind for the epic-run executor (hermes-agent-dkt.14, task 2.6).

Claims a run's required issue in Beads, as the run's actor, outside the
board lock (:func:`hermes_cli.beads_claims.claim_issue`). An issue the actor
already holds is confirmed by reading it by ID, not claimed again. An issue
someone else holds fails with the owner named, and the card waits.

A claim whose outcome is unknown (for example one interrupted by a restart)
is settled by the observer: it reads the issue by ID and reports whether the
run's actor holds it.
"""

from __future__ import annotations

from typing import Callable, Optional

from gateway.epic_run_executor import (
    ActionKindRegistry,
    ActionOutcome,
    ExecutorAction,
    Observation,
    ObservedAction,
    ObserverRegistry,
    DEFAULT_OBSERVERS,
    DEFAULT_REGISTRY,
)
from hermes_cli import beads_claims
from hermes_cli import kanban_epic_run_beads_claims as board_side


def _target(inputs: dict) -> tuple[Optional[str], Optional[str], Optional[str]]:
    return inputs.get("repo_path"), inputs.get("issue_id"), inputs.get("actor")


def make_handler(**bd_options) -> Callable[[ExecutorAction], ActionOutcome]:
    """The ``claim`` handler. ``bd_options`` (``bd``, ``env``, ``timeout``,
    ``runner``) go to the ``bd`` runner."""
    def claim(action: ExecutorAction) -> ActionOutcome:
        repo, issue_id, actor = _target(action.inputs)
        if not (repo and issue_id and actor):
            return ActionOutcome("failed", reason="the claim names no repository, issue or actor")
        seen = beads_claims.claim_issue(str(repo), str(issue_id), str(actor), **bd_options)
        return ActionOutcome(seen.outcome, seen.to_dict(), reason=None if seen.claimed else seen.summary)
    return claim


def make_observer(**bd_options) -> Callable[[ObservedAction], Observation]:
    """Settles an unknown claim by reading the issue by ID."""
    def observe(target: ObservedAction) -> Observation:
        repo, issue_id, actor = _target(target.inputs)
        if not (repo and issue_id and actor):
            return Observation("pending", reason="the claim names no repository, issue or actor")
        seen = beads_claims.read_claim(str(repo), str(issue_id), str(actor), **bd_options)
        if seen.outcome == "unknown":
            return Observation("pending", seen.to_dict(), reason=seen.summary)
        return Observation(seen.outcome, seen.to_dict(), reason=seen.summary)
    return observe


def install(
    *, registry: Optional[ActionKindRegistry] = None, observers: Optional[ObserverRegistry] = None,
    **bd_options,
) -> None:
    """Register the ``claim`` handler, its observer and the run phase that reserves claims."""
    (DEFAULT_REGISTRY if registry is None else registry).register("claim", make_handler(**bd_options))
    (DEFAULT_OBSERVERS if observers is None else observers).register("claim", make_observer(**bd_options))
    board_side.install()
