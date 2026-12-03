"""The ``file`` action kind for the epic-run executor (hermes-agent-dkt.19, task 3.4).

Files one run-handoff discovery in Beads outside the board lock
(:func:`hermes_cli.beads_discoveries.file_discovery`): an issue already carrying the discovery's
reference is reused, never filed again. A filing whose outcome is unknown (for example one
interrupted by a restart) is settled by the observer, which looks the issue up by that reference.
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
from hermes_cli import beads_discoveries
from hermes_cli import kanban_run_discoveries as board_side


def make_handler(**bd_options) -> Callable[[ExecutorAction], ActionOutcome]:
    """The ``file`` handler. ``bd_options`` (``bd``, ``env``, ``timeout``, ``runner``) go to the
    ``bd`` runner."""
    def file(action: ExecutorAction) -> ActionOutcome:
        i = action.inputs
        repo, did, actor = i.get("repo_path"), i.get("discovery_id"), i.get("actor")
        if not (repo and did and actor and i.get("title")):
            return ActionOutcome("failed", reason="the filing names no repository, discovery, actor or title")
        seen = beads_discoveries.file_discovery(
            str(repo), str(did), title=str(i["title"]), description=str(i.get("description") or ""),
            actor=str(actor), parent=i.get("parent"), blocks=i.get("blocks"),
            discovered_from=i.get("discovered_from"), issue_type=str(i.get("issue_type") or "task"),
            **bd_options)
        return ActionOutcome(seen.outcome, seen.to_dict(), reason=None if seen.filed else seen.summary)
    return file


def make_observer(**bd_options) -> Callable[[ObservedAction], Observation]:
    """Settles an unknown filing by looking the issue up by its discovery reference."""
    def observe(target: ObservedAction) -> Observation:
        repo, did = target.inputs.get("repo_path"), target.inputs.get("discovery_id")
        if not (repo and did):
            return Observation("pending", reason="the filing names no repository or discovery")
        seen = beads_discoveries.read_filed(str(repo), str(did), blocks=target.inputs.get("blocks"), **bd_options)
        if seen.outcome == "unknown":
            return Observation("pending", seen.to_dict(), reason=seen.summary)
        return Observation(seen.outcome, seen.to_dict(), reason=seen.summary)
    return observe


def install(
    *, registry: Optional[ActionKindRegistry] = None, observers: Optional[ObserverRegistry] = None,
    **bd_options,
) -> None:
    """Register the ``file`` handler, its observer and the run phase that records and files discoveries."""
    (DEFAULT_REGISTRY if registry is None else registry).register("file", make_handler(**bd_options))
    (DEFAULT_OBSERVERS if observers is None else observers).register("file", make_observer(**bd_options))
    board_side.install()
