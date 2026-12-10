"""LM Studio preparation progress for the app: model load, prompt reading, and the turn's timings.

LM Studio's OpenAI-compatible stream (the one a Hermes turn uses, since only it carries client
tools) sends nothing before the first token. Its native ``POST /api/v1/chat`` stream reports model
load progress but takes no client tools, so a turn cannot run on it. Hermes therefore loads a cold
model first through a one-token native request and relays its real ``model_load.progress``, then
sends the turn as before. The read phase opens at 0 when the request goes out and ends at 1 with the
first streamed chunk. Between them, the real percentages come from LM Studio's live server log
(``agent/lmstudio_read_watch.py``) when it runs on this machine; each one also counts as a sign of
life for the stale-stream detector, so a long read that is still moving is not cut off. Without the
log, the read stays a timed 0-then-1 bracket, never a guess.

A gateway opens :func:`turn_scope` around one turn with an ``emit(phase, progress, model)`` sink;
outside a scope every hook here is a no-op. The scope belongs to the first agent that reports into
it, so a delegated child on the same thread never paints over its parent's turn.
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterator, Optional

logger = logging.getLogger(__name__)

PHASE_LOAD = "load"
PHASE_READ = "read"
#: At most ~5 updates a second per phase; the 0 that opens a phase and the 1 that ends it always go.
MIN_INTERVAL_S = 0.2

Emit = Callable[[str, float, str], Any]


class _Throttle:
    """Per-phase rate limit: never backwards, never a repeat, start/end always delivered."""

    def __init__(self, emit: Emit, clock: Callable[[], float] = time.monotonic) -> None:
        self._emit, self._clock = emit, clock
        self._last: dict[str, tuple[float, float]] = {}
        self._lock = threading.Lock()

    def update(self, phase: str, progress: Any, model: str, *, force: bool = False) -> None:
        try:
            value = min(1.0, max(0.0, float(progress)))
        except (TypeError, ValueError):
            return
        now = self._clock()
        with self._lock:
            last = self._last.get(phase)
            if last is not None:
                last_at, last_value = last
                if value <= last_value:  # never backwards, never a repeat (one 1 per phase)
                    return
                if not force and value < 1.0 and now - last_at < MIN_INTERVAL_S:
                    return
            self._last[phase] = (now, value)
        try:
            self._emit(phase, value, model)
        except Exception:
            logger.debug("model progress sink failed", exc_info=True)

    def start(self, phase: str, model: str) -> None:
        with self._lock:
            self._last.pop(phase, None)
        self.update(phase, 0.0, model, force=True)

    def end(self, phase: str, model: str) -> None:
        self.update(phase, 1.0, model, force=True)


@dataclass
class TurnProgress:
    """One gateway turn: the progress sink and what the LM Studio calls of the turn measured."""

    emit: Emit
    throttle: _Throttle = field(init=False)
    owner: Optional[int] = None
    calls: int = 0
    load_seconds: Optional[float] = None
    read_seconds: Optional[float] = None
    output_tokens: int = 0
    generation_seconds: float = 0.0

    def __post_init__(self) -> None:
        self.throttle = _Throttle(self.emit)

    def claims(self, agent: Any) -> bool:
        """True when ``agent`` is this turn's agent (the first one to report claims it)."""
        if agent is None or getattr(agent, "is_subagent", False):
            return False
        if self.owner is None:
            self.owner = id(agent)
        return self.owner == id(agent)

    def record_load(self, seconds: Optional[float]) -> None:
        if seconds is not None:
            self.load_seconds = (self.load_seconds or 0.0) + max(0.0, float(seconds))

    def timings(self) -> Optional[dict]:
        """The ``message.complete`` ``timings`` block, or None when no LM Studio call ran."""
        if not self.calls and self.load_seconds is None:
            return None
        tps = None
        if self.output_tokens > 0 and self.generation_seconds > 0:
            tps = round(self.output_tokens / self.generation_seconds, 1)
        return {
            "load_seconds": None if self.load_seconds is None else round(self.load_seconds, 2),
            "read_seconds": None if self.read_seconds is None else round(self.read_seconds, 2),
            "tokens_per_second": tps,
            "cold_start": self.load_seconds is not None,
        }


_TURN: contextvars.ContextVar[Optional[TurnProgress]] = contextvars.ContextVar("lmstudio_turn_progress", default=None)


@contextlib.contextmanager
def turn_scope(emit: Optional[Emit]) -> Iterator[Optional[TurnProgress]]:
    """Collect LM Studio progress for the turn run inside the block; yields None for no sink."""
    if emit is None:
        yield None
        return
    turn = TurnProgress(emit)
    token = _TURN.set(turn)
    try:
        yield turn
    finally:
        _TURN.reset(token)


def current_turn(agent: Any) -> Optional[TurnProgress]:
    turn = _TURN.get()
    return turn if turn is not None and turn.claims(agent) else None


# ── route detection and the model list ────────────────────────────────────────────────────


def is_lmstudio_route(agent: Any) -> bool:
    """A chat-completions route served by LM Studio: the ``lmstudio`` provider, or any other provider
    (``custom`` or a named entry like ``local-lmstudio``) whose local endpoint fingerprints as LM
    Studio (``detect_local_server_type``, cached)."""
    if str(getattr(agent, "api_mode", "") or "") not in ("", "chat_completions"):
        return False
    provider = str(getattr(agent, "provider", "") or "").strip().lower()
    if provider == "lmstudio":
        return True
    # Any other provider (``custom``, or a named entry such as ``local-lmstudio``) counts only when
    # its endpoint is local and fingerprints as LM Studio; hosted providers never reach the probe.
    base_url = str(getattr(agent, "base_url", "") or "")
    try:
        from agent.model_metadata import detect_local_server_type, is_local_endpoint

        return is_local_endpoint(base_url) and detect_local_server_type(
            base_url, api_key=str(getattr(agent, "api_key", "") or "")) == "lm-studio"
    except Exception:
        logger.debug("LM Studio route detection failed", exc_info=True)
        return False


def _model_entry(agent: Any) -> Optional[dict]:
    from hermes_cli.models_local import _lmstudio_entry_for, _lmstudio_raw_models_or_none

    raw = _lmstudio_raw_models_or_none(getattr(agent, "api_key", ""), getattr(agent, "base_url", ""), 3)
    return _lmstudio_entry_for(raw or [], str(getattr(agent, "model", "") or ""))


def _display_name(entry: Optional[dict], model: str) -> str:
    name = entry.get("display_name") if isinstance(entry, dict) else None
    return name.strip() if isinstance(name, str) and name.strip() else model


def _is_loaded(entry: dict) -> bool:
    instances = entry.get("loaded_instances")
    return isinstance(instances, list) and bool(instances)


# ── the native load ────────────────────────────────────────────────────────────────────────


def _sse_events(lines: Iterator[str]) -> Iterator[dict]:
    for line in lines:
        if not line.startswith("data:"):
            continue
        try:
            event = json.loads(line[5:].strip())
        except ValueError:
            continue
        if isinstance(event, dict):
            yield event


def stream_native_load(
    base_url: str, model: str, api_key: Optional[str], *, on_progress: Callable[[float], None],
    context_length: Optional[int] = None, interrupted: Callable[[], bool] = lambda: False,
    timeout: float = 300.0,
) -> tuple[bool, Optional[float]]:
    """Load ``model`` through LM Studio's native chat stream (one output token, not stored),
    relaying ``model_load.progress``. Returns ``(loaded, load_seconds)``: ``loaded`` is true once
    the server reported the load done (or the model was already loaded and it streamed on).
    Raises ``InterruptedError`` when ``interrupted()`` turns true; other failures return false."""
    import httpx

    from hermes_cli.models_local import _lmstudio_request_headers, _lmstudio_server_root

    root = _lmstudio_server_root(base_url)
    if not root:
        return False, None
    payload: dict[str, Any] = {"model": model, "input": ".", "stream": True, "max_output_tokens": 1, "store": False}
    if isinstance(context_length, int) and not isinstance(context_length, bool) and context_length > 0:
        payload["context_length"] = context_length
    started = time.monotonic()
    loaded, load_seconds = False, None
    headers = {**_lmstudio_request_headers(api_key), "Content-Type": "application/json"}
    timeouts = httpx.Timeout(connect=5.0, read=timeout, write=10.0, pool=5.0)
    try:
        with httpx.Client(timeout=timeouts, trust_env=False) as client, client.stream(
                "POST", root + "/api/v1/chat", json=payload, headers=headers) as response:
            if response.status_code != 200:
                logger.info("LM Studio native load of %s refused: HTTP %s", model, response.status_code)
                return False, None
            for event in _sse_events(response.iter_lines()):
                if interrupted():
                    raise InterruptedError("Agent interrupted during LM Studio model load")
                kind = event.get("type")
                if kind == "model_load.progress":
                    on_progress(event.get("progress", 0.0))
                elif kind == "model_load.end":
                    loaded = True
                    seconds = event.get("load_time_seconds")
                    load_seconds = float(seconds) if isinstance(seconds, (int, float)) else time.monotonic() - started
                elif kind in ("prompt_processing.start", "message.start", "message.delta", "chat.end"):
                    # Past the load (or the model was already up): nothing more to relay.
                    loaded = True
                    break
                elif kind == "error":
                    logger.info("LM Studio native load of %s failed: %s", model, event.get("error"))
                    break
    except InterruptedError:
        raise
    except Exception as exc:
        logger.info("LM Studio native load of %s failed: %s", model, exc)
    return loaded, load_seconds


def load_with_progress(agent: Any, turn: TurnProgress, model_label: str,
                       context_length: Optional[int] = None) -> tuple[bool, Optional[float]]:
    """Run the native load, relaying it as the ``load`` phase and recording it on ``turn``."""
    throttle = turn.throttle
    throttle.start(PHASE_LOAD, model_label)

    def _progress(value: Any) -> None:
        touch = getattr(agent, "_touch_activity", None)
        if callable(touch):
            with contextlib.suppress(Exception):
                touch("loading the model")
        throttle.update(PHASE_LOAD, value, model_label)

    loaded, seconds = stream_native_load(
        str(getattr(agent, "base_url", "") or ""), str(getattr(agent, "model", "") or ""),
        getattr(agent, "api_key", ""), on_progress=_progress, context_length=context_length,
        interrupted=lambda: bool(getattr(agent, "_interrupt_requested", False)))
    if loaded:
        throttle.end(PHASE_LOAD, model_label)
        turn.record_load(seconds)
    return loaded, seconds


# ── hooks on one streamed chat-completions call ───────────────────────────────────────────


@dataclass
class CallProgress:
    turn: TurnProgress
    model_label: str
    sent_at: float
    first_chunk_at: Optional[float] = None
    #: The streaming call, whose ``last_chunk_time`` a read update refreshes (stale detector).
    liveness: Any = None
    agent: Any = None
    subscription: Any = None


def _instance_ids(entry: Optional[dict]) -> list[str]:
    instances = entry.get("loaded_instances") if isinstance(entry, dict) else None
    return [i["id"] for i in instances or [] if isinstance(i, dict) and isinstance(i.get("id"), str)]


def _on_read(call: CallProgress, value: float) -> None:
    """One real reading percentage from LM Studio's log, before the first chunk."""
    if call.first_chunk_at is not None or not 0.0 < value < 1.0:
        return  # 1 belongs to the first chunk; 0 opens another prompt's read
    call.turn.throttle.update(PHASE_READ, value, call.model_label)
    clock = getattr(call.liveness, "last_chunk_time", None)
    if isinstance(clock, dict):
        clock["t"] = time.time()  # reading is progress: not a stalled stream
    touch = getattr(call.agent, "_touch_activity", None)
    if callable(touch):
        with contextlib.suppress(Exception):
            touch("reading the prompt")


def _watch_read(agent: Any, call: CallProgress, entry: Optional[dict]) -> None:
    from agent import lmstudio_read_watch as read_watch

    if not read_watch.enabled() or not read_watch.on_this_machine(str(getattr(agent, "base_url", "") or "")):
        return
    names = [str(getattr(agent, "model", "") or ""), *_instance_ids(entry)]
    try:
        call.subscription = read_watch.watcher().subscribe(names, lambda value: _on_read(call, value))
    except Exception:
        logger.debug("LM Studio read-progress watch failed", exc_info=True)


def begin_call(agent: Any, liveness: Any = None) -> Optional[CallProgress]:
    """Before an LM Studio request of a gateway turn: load a cold model with progress, then open
    the read phase (with real percentages from LM Studio's log when it is on this machine).
    ``liveness`` is the streaming call whose stale clock a read update refreshes. None (and no
    traffic) outside a turn scope or on another route. Pair with :func:`finish_call`."""
    turn = current_turn(agent)
    if turn is None or not is_lmstudio_route(agent):
        return None
    model = str(getattr(agent, "model", "") or "")
    try:
        entry = _model_entry(agent)
    except Exception:
        logger.debug("LM Studio model list failed", exc_info=True)
        entry = None
    label = _display_name(entry, model)
    if entry is not None and not _is_loaded(entry):
        context = None
        if str(getattr(agent, "provider", "") or "").strip().lower() == "lmstudio":
            context = getattr(agent, "_config_context_length", None)
        load_with_progress(agent, turn, label, context)
    turn.calls += 1
    turn.throttle.start(PHASE_READ, label)
    call = CallProgress(turn, label, time.monotonic(), liveness=liveness, agent=agent)
    _watch_read(agent, call, entry)
    return call


def _close_watch(call: CallProgress) -> None:
    sub, call.subscription = call.subscription, None
    if sub is not None:
        with contextlib.suppress(Exception):
            sub.close()


def finish_call(call: Optional[CallProgress]) -> None:
    """The call is over, however it ended: stop listening for its read progress."""
    if call is not None:
        _close_watch(call)


def first_chunk(call: Optional[CallProgress]) -> None:
    """The first streamed chunk arrived: the read phase is over."""
    if call is None or call.first_chunk_at is not None:
        return
    call.first_chunk_at = time.monotonic()
    _close_watch(call)
    call.turn.throttle.end(PHASE_READ, call.model_label)
    if call.turn.read_seconds is None:
        call.turn.read_seconds = call.first_chunk_at - call.sent_at


def end_call(call: Optional[CallProgress], response: Any) -> None:
    """The call returned: add its output tokens and generation time to the turn's rate."""
    if call is None or call.first_chunk_at is None:
        return
    usage = getattr(response, "usage", None)
    tokens = getattr(usage, "completion_tokens", None)
    if tokens is None and isinstance(usage, dict):
        tokens = usage.get("completion_tokens")
    if not isinstance(tokens, int) or isinstance(tokens, bool) or tokens <= 0:
        return
    elapsed = time.monotonic() - call.first_chunk_at
    if elapsed > 0:
        call.turn.output_tokens += tokens
        call.turn.generation_seconds += elapsed


def preload_progress(agent: Any) -> Optional[Callable[[str], tuple[bool, Optional[float]]]]:
    """For ``ensure_lmstudio_model_loaded``: inside a turn scope, a loader that relays the cold load
    (``loader(model)`` -> ``(loaded, seconds)``); None otherwise, so the plain load endpoint runs."""
    turn = current_turn(agent)
    if turn is None:
        return None

    def _loader(model: str, context_length: Optional[int] = None, label: Optional[str] = None):
        return load_with_progress(agent, turn, label or model, context_length)

    return _loader
