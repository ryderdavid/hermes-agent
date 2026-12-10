"""The ``beads_health`` observe target for the epic-run executor
(hermes-agent-y2n, task 2.3).

Runs :func:`hermes_cli.beads_health.check_beads_health` outside the board
lock and reports the whole result. A Beads problem is a successful
observation whose result says ``healthy: false``; only a check that cannot
run at all (for example a run with no repository path) fails.
"""

from __future__ import annotations

from typing import Callable, Optional

from gateway.epic_run_executor import (
    ActionKindRegistry,
    ActionOutcome,
    ExecutorAction,
    ObserveTargets,
    register_observe_target,
)
from hermes_cli import beads_health
from hermes_cli import kanban_epic_run_beads_health as board_side

CheckFn = Callable[..., beads_health.BeadsHealth]


def make_observer(check: CheckFn = beads_health.check_beads_health) -> Callable[[ExecutorAction], ActionOutcome]:
    def observe(action: ExecutorAction) -> ActionOutcome:
        inputs = action.inputs
        repo = inputs.get("repo_path")
        if not repo:
            return ActionOutcome("failed", reason="the run names no repository path to check")
        health = check(
            str(repo), epic_id=inputs.get("epic_id"), intended_board=inputs.get("intended_board"),
            fork_url=inputs.get("fork_url"),
        )
        return ActionOutcome("succeeded", health.to_dict(), reason=None if health.healthy else health.summary)
    return observe


def install(
    *, registry: Optional[ActionKindRegistry] = None, targets: Optional[ObserveTargets] = None,
    check: CheckFn = beads_health.check_beads_health,
) -> None:
    """Register the observe target, the run phase that requests checks, and the
    store-outage phase that tracks a Beads outage."""
    register_observe_target(board_side.TARGET, make_observer(check), registry=registry, targets=targets)
    board_side.install()
    # Store outages (bead 1.8) follow the health checks, before claims are reserved.
    from hermes_cli import kanban_run_store_outage
    kanban_run_store_outage.install()
