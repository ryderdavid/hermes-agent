"""The epic-run executor: runs reserved run actions outside the board lock.

Design Decision 1 of ``beads-epic-runner``. One small deterministic gateway
component, not an agent card. Each poll claims reserved actions from every
board (a short compare-and-swap transaction, see
:func:`hermes_cli.kanban_epic_runs.claim_actions`), runs each on a worker
thread, and writes what it saw back to the action row. The run step decides
on a later tick whether that result is accepted.

Later phases plug in each kind's implementation with
:func:`register_action_kind`. A kind without an implementation stays
reserved. A handler that raises, or returns something other than an
:class:`ActionOutcome`, is recorded as ``unknown``: the run holds it until an
observation settles it, and it is never run again under a new key.

Settle observations (hermes-agent-dkt.11) are ``observe`` actions the run
step reserves for an unknown action. The executor always claims them, on any
run, and answers each with the observer registered for the unknown action's
kind (:func:`register_observer`): it reads the external truth (the staging
revision for a deploy, the branch ref for an integrate) and returns an
:class:`Observation` whose verdict is ``succeeded``, ``failed`` or
``pending``. With no observer, or an observer that raises, the action stays
pending.

Other ``observe`` actions read one named target (``inputs["target"]``, for
example ``beads_health``). :func:`register_observe_target` plugs in a reader
for a target; an observe action naming no registered target fails with that
reason instead of running.
"""

from __future__ import annotations

import contextlib
import logging
import sqlite3
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from contextvars import Context
from dataclasses import dataclass, field
from typing import Callable, Iterable, Optional

from hermes_cli import kanban_epic_runs as runs

logger = logging.getLogger(__name__)

DEFAULT_MAX_WORKERS = 8


@dataclass(frozen=True)
class ExecutorAction:
    """What a handler receives: one claimed action, decoded."""

    id: int
    board: str
    run_id: str
    kind: str
    key: str
    expected_head: Optional[str]
    inputs: dict
    attempt: int

    @property
    def operation_id(self) -> str:
        """Stable idempotency token to hand to external systems."""
        return runs.operation_id(self.run_id, self.key)


@dataclass(frozen=True)
class ActionOutcome:
    """What a handler saw. ``outcome`` is ``succeeded``, ``failed`` or
    ``unknown`` (the effect may or may not have happened)."""

    outcome: str
    result: dict = field(default_factory=dict)
    reason: Optional[str] = None


ActionHandler = Callable[[ExecutorAction], ActionOutcome]


@dataclass(frozen=True)
class ObservedAction:
    """What an observer receives: the unknown action to settle."""

    id: int
    board: str
    run_id: str
    kind: str
    key: str
    expected_head: Optional[str]
    inputs: dict
    round: int

    @property
    def operation_id(self) -> str:
        """The idempotency token the action was run with."""
        return runs.operation_id(self.run_id, self.key)


@dataclass(frozen=True)
class Observation:
    """What an observer read. ``verdict`` is ``succeeded`` or ``failed`` when
    the external truth settles the action, else ``pending``."""

    verdict: str
    result: dict = field(default_factory=dict)
    reason: Optional[str] = None


Observer = Callable[[ObservedAction], Observation]


class ActionKindRegistry:
    """Maps each action kind to its implementation."""

    def __init__(self) -> None:
        self._handlers: dict[str, ActionHandler] = {}
        self._lock = threading.Lock()

    def register(self, kind: str, handler: ActionHandler) -> None:
        if kind not in runs.ACTION_KINDS:
            raise ValueError(f"unknown epic-run action kind {kind!r}")
        with self._lock:
            self._handlers[kind] = handler

    def unregister(self, kind: str) -> None:
        with self._lock:
            self._handlers.pop(kind, None)

    def get(self, kind: str) -> Optional[ActionHandler]:
        with self._lock:
            return self._handlers.get(kind)

    def kinds(self) -> frozenset:
        with self._lock:
            return frozenset(self._handlers)


class ObserverRegistry(ActionKindRegistry):
    """Maps each action kind to the observer that settles its unknown outcomes."""


class ObserveTargets:
    """Maps an ``observe`` action's ``inputs["target"]`` to its reader. It is
    itself the ``observe`` handler: it dispatches on the target."""

    def __init__(self) -> None:
        self._targets: dict[str, ActionHandler] = {}
        self._lock = threading.Lock()

    def register(self, target: str, handler: ActionHandler) -> None:
        with self._lock:
            self._targets[target] = handler

    def get(self, target: str) -> Optional[ActionHandler]:
        with self._lock:
            return self._targets.get(target)

    def __call__(self, action: ExecutorAction) -> ActionOutcome:
        target = str(action.inputs.get("target") or "")
        handler = self.get(target)
        if handler is None:
            return ActionOutcome("failed", reason=f"no reader for observe target {target!r}")
        return handler(action)


DEFAULT_REGISTRY = ActionKindRegistry()
DEFAULT_OBSERVERS = ObserverRegistry()
DEFAULT_OBSERVE_TARGETS = ObserveTargets()


def register_action_kind(kind: str, handler: ActionHandler) -> None:
    """Plug in the implementation of one action kind for the gateway executor."""
    DEFAULT_REGISTRY.register(kind, handler)


def register_observer(kind: str, observer: Observer) -> None:
    """Plug in how the gateway executor reads the truth about one kind's
    unknown outcomes."""
    DEFAULT_OBSERVERS.register(kind, observer)


def register_observe_target(
    target: str, handler: ActionHandler, *,
    registry: Optional[ActionKindRegistry] = None, targets: Optional[ObserveTargets] = None,
) -> None:
    """Plug in the reader for one ``observe`` target, and make the registry
    run ``observe`` actions through the target dispatcher."""
    targets = DEFAULT_OBSERVE_TARGETS if targets is None else targets
    registry = DEFAULT_REGISTRY if registry is None else registry
    targets.register(target, handler)
    registry.register("observe", targets)


def _default_connect(board: str) -> sqlite3.Connection:
    from hermes_cli import kanban_db as _kb
    from hermes_cli import kanban_db_connect as _kbc
    with _kb.pin_first_board_resolution():
        return _kbc.connect(board=board)


class EpicRunExecutor:
    """Claims reserved actions and runs them on a bounded thread pool.

    :meth:`poll_once` never waits for a handler, so the dispatcher loop that
    calls it is never held up by a slow external action.
    """

    def __init__(
        self,
        board_slugs: Callable[[], Iterable[str]],
        *,
        registry: ActionKindRegistry = DEFAULT_REGISTRY,
        observers: ObserverRegistry = DEFAULT_OBSERVERS,
        max_workers: int = DEFAULT_MAX_WORKERS,
        max_verify_per_run: int = runs.MAX_VERIFY_PER_RUN,
        connect: Callable[[str], sqlite3.Connection] = _default_connect,
        executor_id: str = runs.EXECUTOR_INSTANCE_ID,
        skip_board: Callable[[str], bool] = lambda _slug: False,
        is_corrupt_board_error: Callable[[Exception], bool] = lambda _exc: False,
        on_recorded: Optional[Callable[[ExecutorAction, ActionOutcome], None]] = None,
    ) -> None:
        self._board_slugs = board_slugs
        # The dispatcher owns board quarantine: a board it disabled as corrupt is
        # skipped here, and a corrupt-board error is left for the dispatcher to
        # report once, without a traceback.
        self._skip_board = skip_board
        self._is_corrupt_board_error = is_corrupt_board_error
        self._registry = registry
        self._observers = observers
        self._max_workers = max(1, int(max_workers))
        self._max_verify = max(1, int(max_verify_per_run))
        self._connect = connect
        self.executor_id = executor_id
        # Called once a result is on the action row, so the dispatcher can step the run now
        # instead of on its next tick (hermes-agent-dkt.61).
        self._on_recorded = on_recorded
        self._pool = ThreadPoolExecutor(max_workers=self._max_workers, thread_name_prefix="epic-run-exec")
        self._inflight: dict[int, Future] = {}
        self._lock = threading.Lock()

    def _free_slots(self) -> int:
        with self._lock:
            for action_id in [a for a, f in self._inflight.items() if f.done()]:
                self._inflight.pop(action_id, None)
            return self._max_workers - len(self._inflight)

    def poll_once(self) -> list[ExecutorAction]:
        """Claim what may run now on every board and start it. Returns the
        actions started by this poll."""
        started: list[ExecutorAction] = []
        kinds = self._registry.kinds()
        for board in list(self._board_slugs()):
            if self._skip_board(board):
                continue
            free = self._free_slots()
            if free <= 0:
                break
            try:
                with contextlib.closing(self._connect(board)) as conn:
                    rows = runs.claim_actions(
                        conn, executor_id=self.executor_id, kinds=kinds, limit=free,
                        max_verify_per_run=self._max_verify, settle_observations=True,
                    )
            except Exception as exc:
                if self._is_corrupt_board_error(exc):
                    logger.debug("epic run executor: board %s looks corrupt; skipped", board)
                else:
                    logger.exception("epic run executor: claim failed on board %s", board)
                continue
            for row in rows:
                action = ExecutorAction(
                    id=int(row["id"]), board=board, run_id=row["run_id"], kind=row["kind"],
                    key=row["action_key"], expected_head=row["expected_head"],
                    inputs=runs.action_inputs(row), attempt=int(row["attempts"]),
                )
                future = self._pool.submit(Context().run, self._run_action, action)
                with self._lock:
                    self._inflight[action.id] = future
                started.append(action)
        return started

    def _observe(self, action: ExecutorAction) -> ActionOutcome:
        """Answer a settle observation with the target kind's observer."""
        inputs = action.inputs
        target = ObservedAction(
            id=int(inputs.get("settles") or 0), board=action.board, run_id=action.run_id,
            kind=str(inputs.get("kind") or ""), key=str(inputs.get("action_key") or ""),
            expected_head=inputs.get("expected_head"), inputs=dict(inputs.get("inputs") or {}),
            round=int(inputs.get("round") or 1),
        )
        observer = self._observers.get(target.kind)
        if observer is None:
            return ActionOutcome(
                "succeeded", {"verdict": "pending"},
                reason=f"no observer for {target.kind!r} actions",
            )
        seen = observer(target)
        if not isinstance(seen, Observation) or seen.verdict not in runs.OBSERVE_VERDICTS:
            return ActionOutcome("succeeded", {"verdict": "pending"}, reason="observer gave no verdict")
        return ActionOutcome(
            "succeeded", {"verdict": seen.verdict, "observed": dict(seen.result)}, reason=seen.reason,
        )

    def _run_action(self, action: ExecutorAction) -> None:
        handler = self._registry.get(action.kind)
        try:
            if runs.is_settle_observation(action.kind, action.key):
                outcome = self._observe(action)
            elif handler is None:
                raise RuntimeError(f"no handler for action kind {action.kind!r}")
            else:
                outcome = handler(action)
            if not isinstance(outcome, ActionOutcome):
                outcome = ActionOutcome("unknown", reason=f"handler returned {type(outcome).__name__}")
        except Exception as exc:
            logger.warning("epic run executor: %s action %s raised: %s", action.kind, action.id, exc)
            outcome = ActionOutcome("unknown", reason=f"handler raised: {exc}")
        try:
            with contextlib.closing(self._connect(action.board)) as conn:
                recorded = runs.record_action_result(
                    conn, action.id, outcome=outcome.outcome, result=outcome.result,
                    reason=outcome.reason, executor_id=self.executor_id,
                )
            if not recorded:
                logger.info("epic run executor: action %s was no longer ours; result dropped", action.id)
        except Exception:
            # The row stays ``running``; startup recovery settles it after a restart.
            logger.exception("epic run executor: could not record action %s", action.id)
            return
        if recorded and self._on_recorded is not None:
            try:
                self._on_recorded(action, outcome)
            except Exception:
                logger.exception("epic run executor: wake after action %s failed", action.id)

    def inflight(self) -> list[int]:
        with self._lock:
            return [a for a, f in self._inflight.items() if not f.done()]

    def wait_idle(self, timeout: Optional[float] = None) -> bool:
        """Wait until every started action has been recorded (tests, shutdown)."""
        with self._lock:
            futures = list(self._inflight.values())
        from concurrent.futures import wait
        _done, pending = wait(futures, timeout=timeout)
        return not pending

    def shutdown(self, *, wait: bool = False) -> None:
        self._pool.shutdown(wait=wait, cancel_futures=True)


# --------------------------------------------------------------------------
# Built-in kinds
# --------------------------------------------------------------------------

def _run_handoff_commit(action: ExecutorAction) -> ActionOutcome:
    """The runner's commit of a run card's checkout after its worker exited (hermes-agent-dkt.17)."""
    from hermes_cli.kanban_run_handoff import commit_handoff
    outcome, result, reason = commit_handoff(action.inputs)
    return ActionOutcome(outcome, result, reason)


def _run_handoff_commit_observer(target: ObservedAction) -> Observation:
    from hermes_cli.kanban_run_handoff import observe_commit
    verdict, result, reason = observe_commit(target.inputs)
    return Observation(verdict, result, reason)


def _run_handoff_verify(action: ExecutorAction) -> ActionOutcome:
    """Verification of a stamped run handoff in a sealed context (hermes-agent-dkt.18), or delivery's
    final combined check of the integrated revision (hermes-agent-dkt.23). A read: an interrupted
    one simply runs again."""
    from hermes_cli.kanban_run_delivery import is_final_check, run_final_check
    from hermes_cli.kanban_run_verify import run_verification
    run = run_final_check if is_final_check(action.kind, action.key) else run_verification
    outcome, result, reason = run(action.inputs, run_id=action.run_id, attempt=action.attempt)
    return ActionOutcome(outcome, result, reason)


def _run_integrate(action: ExecutorAction) -> ActionOutcome:
    """Private combined build, checks and compare-and-swap of an accepted handoff onto the run's
    integration branch (hermes-agent-dkt.21). Never rerun: an interrupted one is settled by
    observing the ref."""
    from hermes_cli.kanban_run_integrate import run_integration
    outcome, result, reason = run_integration(action.inputs, run_id=action.run_id, action_id=action.id,
                                              attempt=action.attempt)
    return ActionOutcome(outcome, result, reason)


def _run_integrate_observer(target: ObservedAction) -> Observation:
    from hermes_cli.kanban_run_integrate import observe_integration
    verdict, result, reason = observe_integration(target.inputs, run_id=target.run_id, action_id=target.id)
    return Observation(verdict, result, reason)


DEFAULT_REGISTRY.register("commit", _run_handoff_commit)
DEFAULT_OBSERVERS.register("commit", _run_handoff_commit_observer)
DEFAULT_REGISTRY.register("verify", _run_handoff_verify)
DEFAULT_REGISTRY.register("integrate", _run_integrate)
DEFAULT_OBSERVERS.register("integrate", _run_integrate_observer)
