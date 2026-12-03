"""The ``closeout`` action kind for the epic-run executor (hermes-agent-dkt.55).

The last delivery step: removes the run's attempt checkouts and ``wt/`` branches, tidies the run's
Beads audit lines and reads the epic, outside the board lock
(:func:`hermes_cli.kanban_run_closeout.run_closeout`). Every part is idempotent, so an interrupted
closeout is settled as failed and the run reserves the next round.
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
from hermes_cli import kanban_run_closeout as closeout


def make_handler(epic_reader: closeout.EpicReader = closeout.read_epic) -> Callable[[ExecutorAction], ActionOutcome]:
    def run(action: ExecutorAction) -> ActionOutcome:
        outcome, result, reason = closeout.run_closeout(action.inputs, epic_reader=epic_reader)
        return ActionOutcome(outcome, result, reason=reason)
    return run


def observe(target: ObservedAction) -> Observation:
    verdict, result, reason = closeout.observe_closeout(target.inputs)
    return Observation(verdict, result, reason=reason)


def install(*, registry: Optional[ActionKindRegistry] = None, observers: Optional[ObserverRegistry] = None,
            epic_reader: closeout.EpicReader = closeout.read_epic) -> None:
    """Register the ``closeout`` handler and its observer."""
    (DEFAULT_REGISTRY if registry is None else registry).register(closeout.CLOSEOUT_KIND, make_handler(epic_reader))
    (DEFAULT_OBSERVERS if observers is None else observers).register(closeout.CLOSEOUT_KIND, observe)
