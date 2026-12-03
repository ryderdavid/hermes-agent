"""A finite budget with a real progress test (beads-epic-runner, Durability Decision 4).

Pure and independent of the board and run tables: callers pass plain values in and get
plain values back.

* :func:`card_limits` resolves the explicit per-card turn and runtime limits and the
  per-issue elapsed-time cap. A card's own override wins, then ``kanban.*`` config, then the
  placeholder defaults below. ``build_kanban_policy`` carries the result in every card's policy.
* :func:`assess_progress` says whether the latest charged attempt made progress. Progress is a
  newly passing acceptance check, or a newly reproduced failure that the attempt's handoff
  records. Commits alone are not progress.
* :func:`attempts_without_progress` counts the trailing charged attempts without progress, and
  :func:`elapsed_cap_reached` applies the elapsed-time cap across retries.

Only charged attempts count. A free interruption (a confirmed restart, or a confirmed provider
outage) is skipped entirely: it neither counts nor sets the baseline.

The defaults are placeholders, to be tuned from acceptance data.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterable, Mapping, Optional, Sequence

# Placeholder defaults. Keep in sync with ``kanban`` in hermes_cli/config_defaults.py (the gateway
# reads config.yaml without merging DEFAULT_CONFIG, so these are the real fallback).
DEFAULT_CARD_MAX_TURNS = 20  # equals hermes_cli.goals.DEFAULT_MAX_TURNS: ordinary goal cards keep it
DEFAULT_CARD_MAX_RUNTIME_SECONDS = 2 * 60 * 60
DEFAULT_ISSUE_ELAPSED_CAP_SECONDS = 8 * 60 * 60
DEFAULT_MAX_ATTEMPTS_WITHOUT_PROGRESS = 2
# Model calls (tool rounds) one run-card attempt may make (hermes-agent-dkt.76). Acceptance runs used
# 7-10 per attempt. Independent of the profile's chat ``agent.max_turns``, which is unlimited by default.
DEFAULT_RUN_WORKER_MAX_ITERATIONS = 100
_ITERATION_CAP_ERROR = re.compile(r"stopped after \d+ model calls without a handoff")

# Seam for bead 1.2 (hermes-agent-dkt.3), which defines what makes an interruption confirmed.
# Until then an attempt-end record marks a free interruption with ``confirmed_restart=True`` or
# with one of these causes. Decision 1 names exactly two free causes; everything else is charged.
FREE_END_CAUSES = frozenset({'confirmed_restart', 'confirmed_provider_outage'})


@dataclass(frozen=True)
class CardLimits:
    max_turns: int
    max_runtime_seconds: int
    issue_elapsed_cap_seconds: int
    max_attempts_without_progress: int

    def as_dict(self) -> dict:
        return {'max_turns': self.max_turns, 'max_runtime_seconds': self.max_runtime_seconds,
                'issue_elapsed_cap_seconds': self.issue_elapsed_cap_seconds,
                'max_attempts_without_progress': self.max_attempts_without_progress}


@dataclass(frozen=True)
class Attempt:
    """One ended attempt on an issue, oldest first in a history.

    ``checks`` maps an acceptance criterion to whether its check passed in this attempt.
    ``reproduced`` names the criteria whose failure this attempt's handoff records as reproduced.
    ``commits`` is carried for the record only: it never counts as progress.
    ``confirmed_restart`` / ``end_cause`` come from the attempt-end record (see FREE_END_CAUSES).
    """
    attempt_id: str
    checks: Mapping[str, bool] = field(default_factory=dict)
    reproduced: frozenset = frozenset()
    commits: tuple = ()
    confirmed_restart: bool = False
    end_cause: Optional[str] = None
    started_at: Optional[float] = None

    @property
    def free(self) -> bool:
        return self.confirmed_restart is True or self.end_cause in FREE_END_CAUSES


@dataclass(frozen=True)
class Progress:
    progress: bool
    reason: str
    attempt_id: Optional[str] = None
    newly_passing: tuple = ()
    newly_reproduced: tuple = ()


def _positive_int(value) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


def card_limits(kanban_config: Optional[Mapping] = None, *, card_max_turns=None,
                card_max_runtime_seconds=None) -> CardLimits:
    """Explicit limits for one card: its own override, else ``kanban.*`` config, else the default."""
    cfg = kanban_config if isinstance(kanban_config, Mapping) else {}

    def pick(override, key, default):
        return _positive_int(override) or _positive_int(cfg.get(key)) or default
    return CardLimits(
        max_turns=pick(card_max_turns, 'card_max_turns', DEFAULT_CARD_MAX_TURNS),
        max_runtime_seconds=pick(card_max_runtime_seconds, 'card_max_runtime_seconds',
                                 DEFAULT_CARD_MAX_RUNTIME_SECONDS),
        issue_elapsed_cap_seconds=pick(None, 'issue_elapsed_cap_seconds', DEFAULT_ISSUE_ELAPSED_CAP_SECONDS),
        max_attempts_without_progress=pick(None, 'max_attempts_without_progress',
                                           DEFAULT_MAX_ATTEMPTS_WITHOUT_PROGRESS))


def run_worker_max_iterations(kanban_config: Optional[Mapping] = None, *, route_max_iterations=None) -> int:
    """The model-call cap of one run-card attempt: the route's ``kanban.run_routes.<route>.max_iterations``,
    else ``kanban.run_worker.max_iterations``, else :data:`DEFAULT_RUN_WORKER_MAX_ITERATIONS`."""
    cfg = kanban_config if isinstance(kanban_config, Mapping) else {}
    section = cfg.get('run_worker') if isinstance(cfg.get('run_worker'), Mapping) else {}
    return (_positive_int(route_max_iterations) or _positive_int(section.get('max_iterations'))
            or DEFAULT_RUN_WORKER_MAX_ITERATIONS)


def iteration_cap_error(max_iterations: int) -> str:
    """How a run-card attempt stopped at its model-call cap reads to the owner."""
    return f"stopped after {max_iterations} model calls without a handoff"


def is_iteration_cap_error(text) -> bool:
    return isinstance(text, str) and _ITERATION_CAP_ERROR.fullmatch(text) is not None


def charged(history: Iterable[Attempt]) -> list:
    return [attempt for attempt in history if not attempt.free]


def _verdict(attempt: Attempt, earlier: Sequence[Attempt]) -> Progress:
    passed_before = {name for prior in earlier for name, ok in prior.checks.items() if ok is True}
    reproduced_before = {name for prior in earlier for name in prior.reproduced}
    newly_passing = tuple(sorted(name for name, ok in attempt.checks.items()
                                 if ok is True and name not in passed_before))
    # A failure counts once, and only before its check has ever passed (afterwards it is a regression).
    newly_reproduced = tuple(sorted(set(attempt.reproduced) - reproduced_before - passed_before))
    if newly_passing or newly_reproduced:
        parts = ([f"newly passing: {', '.join(newly_passing)}"] if newly_passing else []) + \
                ([f"newly reproduced: {', '.join(newly_reproduced)}"] if newly_reproduced else [])
        return Progress(True, '; '.join(parts), attempt.attempt_id, newly_passing, newly_reproduced)
    detail = f' ({len(attempt.commits)} commit(s) alone are not progress)' if attempt.commits else ''
    return Progress(False, f'no newly passing check or newly reproduced failure{detail}', attempt.attempt_id)


def assess_progress(history: Sequence[Attempt]) -> Progress:
    """Did the latest charged attempt make progress over the charged attempts before it?"""
    counted = charged(history)
    if not counted:
        return Progress(False, 'no charged attempts')
    return _verdict(counted[-1], counted[:-1])


def attempts_without_progress(history: Sequence[Attempt]) -> int:
    """Trailing charged attempts without progress; free interruptions are skipped."""
    counted, streak = charged(history), 0
    for index, attempt in enumerate(counted):
        streak = 0 if _verdict(attempt, counted[:index]).progress else streak + 1
    return streak


def elapsed_cap_reached(history: Sequence[Attempt], now: float, cap_seconds: int) -> bool:
    """Wall-clock time since the issue's first attempt started, across every retry."""
    starts = [attempt.started_at for attempt in history if attempt.started_at is not None]
    return bool(starts) and now - min(starts) >= cap_seconds


__all__ = ['DEFAULT_RUN_WORKER_MAX_ITERATIONS', 'FREE_END_CAUSES', 'Attempt', 'CardLimits', 'Progress',
           'assess_progress', 'attempts_without_progress', 'card_limits', 'charged', 'elapsed_cap_reached',
           'is_iteration_cap_error', 'iteration_cap_error', 'run_worker_max_iterations']
