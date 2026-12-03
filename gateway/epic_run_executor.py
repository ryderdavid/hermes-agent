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


DEFAULT_REGISTRY = ActionKindRegistry()


def register_action_kind(kind: str, handler: ActionHandler) -> None:
    """Plug in the implementation of one action kind for the gateway executor."""
    DEFAULT_REGISTRY.register(kind, handler)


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
        max_workers: int = DEFAULT_MAX_WORKERS,
        max_verify_per_run: int = runs.MAX_VERIFY_PER_RUN,
        connect: Callable[[str], sqlite3.Connection] = _default_connect,
        executor_id: str = runs.EXECUTOR_INSTANCE_ID,
    ) -> None:
        self._board_slugs = board_slugs
        self._registry = registry
        self._max_workers = max(1, int(max_workers))
        self._max_verify = max(1, int(max_verify_per_run))
        self._connect = connect
        self.executor_id = executor_id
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
        if not kinds:
            return started
        for board in list(self._board_slugs()):
            free = self._free_slots()
            if free <= 0:
                break
            try:
                with contextlib.closing(self._connect(board)) as conn:
                    rows = runs.claim_actions(
                        conn, executor_id=self.executor_id, kinds=kinds, limit=free,
                        max_verify_per_run=self._max_verify,
                    )
            except Exception:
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

    def _run_action(self, action: ExecutorAction) -> None:
        handler = self._registry.get(action.kind)
        try:
            if handler is None:
                raise RuntimeError(f"no handler for action kind {action.kind!r}")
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
