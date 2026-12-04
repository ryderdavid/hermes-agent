"""Live prompt-reading progress from LM Studio's server log.

LM Studio's tool-capable route (OpenAI-compatible ``/v1/chat/completions``) sends nothing until the
first token, but its server log reports each prompt's reading as it goes::

    [2026-12-03 22:18:28][INFO][ornith-1.5-9b-uncensored] Prompt processing progress: 17.5%

The percentage covers the part of the prompt LM Studio has not cached. ``lms log stream -s server
--json`` streams that log live. One shared :class:`ReadProgressWatcher` per process runs it while a
turn is waiting on LM Studio, hands each line to the subscriber reading on that model, and stops the
CLI after a quiet minute.

Progress lines carry no request id, so a value is passed on only while LM Studio is serving exactly
one request: its llama.cpp lines mark each request (task) starting (``slot launch_slot_``), reading
(``slot print_timing``) and ending (``slot release``). On 2026-12-03 a title request (325 tokens)
ran beside a 30k-token turn; its 98.8% reached the turn, whose bar then sat at 99% (the bar never
goes back) while the real read went 5%, 12%, 19%... While requests overlap, nothing is passed on and
the read shows without a percent. A fresh CLI is waited for (its banner) before the caller's request
goes out, so no request start is missed. A missing ``lms`` CLI or a stream that dies returns
nothing: callers keep their plain start/end bracket. ``HERMES_LMSTUDIO_READ_PROGRESS=0`` turns the
watcher off.
"""

from __future__ import annotations

import atexit
import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Optional
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

_PROGRESS = re.compile(r"\]\[INFO\]\[(?P<model>[^\]]+)\] Prompt processing progress: (?P<pct>\d+(?:\.\d+)?)%")
_TASK = re.compile(r"\bslot +(?P<kind>launch_slot_|print_timing|release): id +\d+ \| task (?P<task>\d+) \|")
_BANNER = "Streaming logs from LM Studio"
#: How long a fresh CLI may take to connect before the caller's request goes out (0.3 s measured).
READY_WAIT_SECONDS = 3.0
#: Keep the CLI up this long after the last subscriber leaves (a turn makes several calls).
IDLE_STOP_SECONDS = 60.0
#: After the CLI fails to start or dies, wait this long before trying again.
RETRY_AFTER_SECONDS = 30.0
_LOOPBACK = {"127.0.0.1", "localhost", "::1"}

Callback = Callable[[float], Any]


def enabled() -> bool:
    return os.environ.get("HERMES_LMSTUDIO_READ_PROGRESS", "1").strip().lower() not in ("0", "false", "no", "off")


def on_this_machine(base_url: str) -> bool:
    """``lms`` talks to the LM Studio on this machine, so only a loopback endpoint qualifies."""
    try:
        host = (urlsplit(base_url).hostname or "").lower()
    except ValueError:
        return False
    return host in _LOOPBACK


def find_lms() -> Optional[str]:
    """The ``lms`` CLI: ``HERMES_LMS_CLI``, then PATH, then LM Studio's own ``~/.lmstudio/bin``."""
    override = os.environ.get("HERMES_LMS_CLI", "").strip()
    candidates = [override] if override else [shutil.which("lms") or "", str(Path.home() / ".lmstudio" / "bin" / "lms")]
    for candidate in candidates:
        if candidate and os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return None


def _content(line: str) -> Optional[str]:
    try:
        event = json.loads(line)
    except ValueError:
        return None
    data = event.get("data") if isinstance(event, dict) else None
    content = data.get("content") if isinstance(data, dict) else None
    return content if isinstance(content, str) else None


def parse_line(line: str) -> Optional[tuple[str, float]]:
    """``(model, progress 0..1)`` from one ``lms log stream --json`` line, else None."""
    content = _content(line)
    match = _PROGRESS.search(content) if content else None
    if match is None:
        return None
    return match.group("model"), min(1.0, max(0.0, float(match.group("pct")) / 100.0))


def parse_task(line: str) -> Optional[tuple[str, int]]:
    """``("start" | "end", task id)`` from a llama.cpp slot line, else None. A ``print_timing`` line
    counts as a start too, in case the launch line came before the stream connected."""
    content = _content(line)
    match = _TASK.search(content) if content else None
    if match is None:
        return None
    return ("end" if match.group("kind") == "release" else "start"), int(match.group("task"))


class Subscription:
    """One read waiting on one model. ``close()`` is idempotent."""

    def __init__(self, watcher: ReadProgressWatcher, models: frozenset[str], callback: Callback) -> None:
        self._watcher, self.models, self.callback = watcher, models, callback
        self.closed = False

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            self._watcher._unsubscribe(self)


class ReadProgressWatcher:
    """Runs ``lms log stream`` while anyone is subscribed and routes progress lines to them."""

    def __init__(self, *, lms_path: Callable[[], Optional[str]] = find_lms,
                 popen: Callable[..., Any] = subprocess.Popen, clock: Callable[[], float] = time.monotonic,
                 idle_stop: float = IDLE_STOP_SECONDS, retry_after: float = RETRY_AFTER_SECONDS) -> None:
        self._lms_path, self._popen, self._clock = lms_path, popen, clock
        self._idle_stop, self._retry_after = idle_stop, retry_after
        self._lock = threading.Lock()
        self._subs: list[Subscription] = []
        self._proc: Any = None
        self._idle_timer: Optional[threading.Timer] = None
        self._retry_at = 0.0
        self._ready = threading.Event()
        self._active: set[int] = set()  # LM Studio tasks started and not yet released
        self._ended: set[int] = set()   # released ones, so a late timing line cannot revive them

    # ── subscribers ──

    def subscribe(self, models: Iterable[str], callback: Callback) -> Optional[Subscription]:
        """Hear progress for any of ``models`` (LM Studio model keys or instance ids). None when the
        log stream cannot run, so the caller knows no values will come."""
        names = frozenset(m.strip().lower() for m in models if isinstance(m, str) and m.strip())
        if not names:
            return None
        with self._lock:
            self._cancel_idle_locked()
            if not self._ensure_running_locked():
                return None
            sub = Subscription(self, names, callback)
            self._subs.append(sub)
            ready = self._ready
        # Outside the lock: the reader thread sets it on the CLI's banner.
        if not ready.wait(READY_WAIT_SECONDS):
            logger.debug("LM Studio log stream not connected after %.1fs", READY_WAIT_SECONDS)
        return sub

    def _unsubscribe(self, sub: Subscription) -> None:
        with self._lock:
            if sub in self._subs:
                self._subs.remove(sub)
            if not self._subs and self._proc is not None and self._idle_timer is None:
                timer = threading.Timer(self._idle_stop, self._idle_check)
                timer.daemon = True
                self._idle_timer = timer
                timer.start()

    def task_event(self, kind: str, task: int) -> None:
        with self._lock:
            if kind == "end":
                self._active.discard(task)
                self._ended.add(task)
                if len(self._ended) > 256:
                    self._ended = set(sorted(self._ended)[-128:])
            elif task not in self._ended:
                self._active.add(task)

    def dispatch(self, model: str, progress: float) -> None:
        """Hand one progress value to the only subscriber reading on ``model``, and only while LM
        Studio serves a single request (the line names no request, so with two it could be either)."""
        key = model.strip().lower()
        with self._lock:
            matching = [s for s in self._subs if key in s.models]
            overlapping = len(self._active) > 1
        if len(matching) != 1 or overlapping:
            return
        try:
            matching[0].callback(progress)
        except Exception:
            logger.debug("LM Studio read-progress callback failed", exc_info=True)

    # ── the CLI process ──

    def _ensure_running_locked(self) -> bool:
        if self._proc is not None and self._proc.poll() is None:
            return True
        self._proc = None
        if self._clock() < self._retry_at:
            return False
        path = self._lms_path()
        if path is None:
            self._retry_at = self._clock() + self._retry_after
            return False
        try:
            proc = self._popen([path, "log", "stream", "-s", "server", "--json"], stdin=subprocess.DEVNULL,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
        except Exception as exc:
            logger.info("LM Studio log stream did not start: %s", exc)
            self._retry_at = self._clock() + self._retry_after
            return False
        self._proc = proc
        self._ready = threading.Event()
        self._active, self._ended = set(), set()
        threading.Thread(target=self._read, args=(proc, self._ready), name="lmstudio-read-progress",
                         daemon=True).start()
        logger.debug("LM Studio log stream started (pid %s)", getattr(proc, "pid", "?"))
        return True

    def _read(self, proc: Any, ready: threading.Event) -> None:
        try:
            for line in proc.stdout:
                if not ready.is_set() and _BANNER in line:
                    ready.set()
                    continue
                task = parse_task(line)
                if task is not None:
                    self.task_event(*task)
                    continue
                parsed = parse_line(line)
                if parsed is not None:
                    self.dispatch(*parsed)
        except Exception:
            logger.debug("LM Studio log stream read failed", exc_info=True)
        ready.set()  # never leave a subscriber waiting on a stream that ended
        with self._lock:
            if self._proc is proc:  # died on its own (not stopped by us): back off before retrying
                self._proc = None
                self._retry_at = self._clock() + self._retry_after
                logger.info("LM Studio log stream ended (exit %s)", proc.poll())

    def _idle_check(self) -> None:
        with self._lock:
            self._idle_timer = None
            if self._subs:
                return
            proc, self._proc = self._proc, None
        _stop(proc)

    def _cancel_idle_locked(self) -> None:
        if self._idle_timer is not None:
            self._idle_timer.cancel()
            self._idle_timer = None

    def stop(self) -> None:
        with self._lock:
            self._cancel_idle_locked()
            proc, self._proc = self._proc, None
        _stop(proc)


def _stop(proc: Any) -> None:
    if proc is None or proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=2)
    except Exception:
        try:
            proc.kill()
        except Exception:
            logger.debug("LM Studio log stream did not stop", exc_info=True)


_WATCHER: Optional[ReadProgressWatcher] = None
_WATCHER_LOCK = threading.Lock()


def watcher() -> ReadProgressWatcher:
    global _WATCHER
    with _WATCHER_LOCK:
        if _WATCHER is None:
            _WATCHER = ReadProgressWatcher()
            atexit.register(_WATCHER.stop)
        return _WATCHER
