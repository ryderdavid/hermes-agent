"""Coalesced wakes for the dispatcher watcher (hermes-agent-dkt.61).

Between two dispatcher ticks the watcher waits on a :class:`RunWaker` instead of sleeping. A wake
(an executor action recorded, a worker this gateway spawned exiting, a chat confirm, resume or
answer, or another process's wake file) makes the watcher run one prompt step: the same board
tick and executor poll the timer runs, in the same loop, so a run's step stays single-writer under
the board's dispatch lock and every action keeps its compare-and-swap claim. The tick schedule is
not moved, so the tick stays the safety net.

Wakes coalesce: any number of requests before the watcher takes them make one step, and steps are
kept ``min_gap_seconds`` apart, so a burst of events never becomes a storm of steps.
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from pathlib import Path
from typing import Callable, Iterable, Optional

from hermes_cli.kanban_run_wake import wake_file_signature

logger = logging.getLogger(__name__)

DEFAULT_POLL_SECONDS = 0.25
DEFAULT_SETTLE_SECONDS = 0.1
DEFAULT_MIN_GAP_SECONDS = 0.5


class RunWaker:
    """Pending wake reasons, the event the watcher waits on, and the cheap probes it polls."""

    def __init__(
        self,
        *,
        wake_file: Optional[Path] = None,
        probes: Iterable[tuple[str, Callable[[], object]]] = (),
        poll_seconds: float = DEFAULT_POLL_SECONDS,
        settle_seconds: float = DEFAULT_SETTLE_SECONDS,
        min_gap_seconds: float = DEFAULT_MIN_GAP_SECONDS,
    ) -> None:
        self._lock = threading.Lock()
        self._pending: set[str] = set()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._event: Optional[asyncio.Event] = None
        self._wake_file = wake_file
        self._file_sig = wake_file_signature(wake_file) if wake_file is not None else None
        self._probes = list(probes)
        self._poll = max(0.01, float(poll_seconds))
        self._settle = max(0.0, float(settle_seconds))
        self._min_gap = max(0.0, float(min_gap_seconds))
        self._last_taken = float("-inf")

    def request(self, reason: str = "") -> None:
        """Ask for a prompt step. Thread-safe; never raises."""
        with self._lock:
            self._pending.add(reason or "wake")
            loop, event = self._loop, self._event
        if loop is not None and event is not None:
            try:
                loop.call_soon_threadsafe(event.set)
            except RuntimeError:
                pass  # the loop has closed: the gateway is stopping

    def pending(self) -> bool:
        with self._lock:
            return bool(self._pending)

    def _bind(self) -> asyncio.Event:
        loop = asyncio.get_running_loop()
        with self._lock:
            if self._loop is not loop or self._event is None:
                self._loop, self._event = loop, asyncio.Event()
            return self._event

    def _poll_sources(self) -> None:
        """Turn a changed wake file or a firing probe into a pending reason."""
        if self._wake_file is not None:
            sig = wake_file_signature(self._wake_file)
            if sig is not None and sig != self._file_sig:
                self._file_sig = sig
                self.request("wake_file")
        for name, probe in self._probes:
            try:
                fired = probe()
            except Exception:
                logger.debug("epic run wake probe %s failed", name, exc_info=True)
                continue
            if fired:
                self.request(name)

    def _take(self) -> list[str]:
        with self._lock:
            reasons = sorted(self._pending)
            self._pending.clear()
        return reasons

    async def wait(self, timeout: float) -> list[str]:
        """Wait up to ``timeout`` seconds for wakes; return the coalesced reasons, or ``[]``."""
        event = self._bind()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + max(0.0, timeout)
        while True:
            event.clear()  # before the check, so a request after it still sets the event
            self._poll_sources()
            if self.pending():
                break
            remaining = deadline - loop.time()
            if remaining <= 0:
                return []
            try:
                await asyncio.wait_for(event.wait(), timeout=min(remaining, self._poll))
            except TimeoutError:
                pass
        # Let a burst collect, and keep steps apart: one step answers all of it.
        delay = max(self._settle, self._last_taken + self._min_gap - time.monotonic())
        if delay > 0:
            await asyncio.sleep(delay)
        self._last_taken = time.monotonic()
        return self._take()


async def sleep_until_next_tick(
    interval: float,
    waker: RunWaker,
    step: Callable[[list[str]], object],
    *,
    running: Callable[[], bool] = lambda: True,
    slice_seconds: float = 1.0,
) -> int:
    """Sleep ``interval`` (floored to 1 s) until the next tick, awaiting ``step(reasons)`` for each
    coalesced wake on the way. Wakes do not move the tick. Checks ``running`` at least every
    ``slice_seconds`` so a stop never waits a full interval. Returns the number of steps run."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(float(interval), 1.0)
    steps = 0
    while running():
        remaining = deadline - loop.time()
        if remaining <= 0:
            break
        reasons = await waker.wait(min(remaining, slice_seconds))
        if not reasons or not running():
            continue
        steps += 1
        try:
            outcome = step(reasons)
            if asyncio.iscoroutine(outcome) or isinstance(outcome, asyncio.Future):
                await outcome
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("kanban dispatcher: epic run wake step failed (%s)", ", ".join(reasons))
    return steps
