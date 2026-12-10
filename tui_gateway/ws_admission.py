"""Per-peer admission for ``/api/ws``: one client cannot use up the process's sockets (hermes-agent-7z9).

A phone in a reconnect loop opened thousands of gateway sockets in minutes and held most of them open,
answering heartbeats; the gateway reached its file-descriptor limit (``socket.accept() out of system
resource``) and stopped accepting anyone. Each socket is counted against its peer (client IP) before
any auth, ticket or handler work: past ``max_sockets`` open at once, or ``max_accepts`` new ones in
``window_s``, the upgrade is refused at once with close code 1013 (try again later). Refusals are
counted per table-wide window of ``window_s`` and written as one summary line per window in which any
occurred, at the window's end (hermes-agent-m82.13). Limits come from ``dashboard.ws_peer_limits``.
"""

from __future__ import annotations

import contextlib
import ipaddress
import logging
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Iterator, Optional

_log = logging.getLogger(__name__)

#: The scope key marking a socket already counted, so the gateway listener's guard and the dashboard
#: route's guard (the same socket passes both) count it once.
ADMITTED_SCOPE_KEY = "hermes.ws_admitted"
#: The close code a refused upgrade gets: "try again later".
REFUSED_CLOSE_CODE = 1013
# Idle peers are dropped once the table grows past this; peers with open sockets always stay.
_PRUNE_AT = 1024
# Peers named in one refusal summary line, most refused first.
_SUMMARY_TOP_PEERS = 5


@dataclass(frozen=True)
class WSPeerLimits:
    max_sockets: int = 32
    max_accepts: int = 20
    window_s: float = 10.0
    loopback_max_sockets: int = 512
    loopback_max_accepts: int = 600


def _non_negative_int(raw: Any, default: int) -> int:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or raw < 0:
        return default
    return int(raw)


def limits_from_config(config: Any) -> WSPeerLimits:
    """``dashboard.ws_peer_limits`` from a loaded config; malformed values fall back to the defaults."""
    defaults = WSPeerLimits()
    dashboard = config.get("dashboard") if isinstance(config, dict) else None
    raw = dashboard.get("ws_peer_limits") if isinstance(dashboard, dict) else None
    if not isinstance(raw, dict):
        return defaults
    window = raw.get("window_s", defaults.window_s)
    if isinstance(window, bool) or not isinstance(window, (int, float)) or window <= 0:
        window = defaults.window_s
    return WSPeerLimits(
        max_sockets=_non_negative_int(raw.get("max_sockets"), defaults.max_sockets),
        max_accepts=_non_negative_int(raw.get("max_accepts"), defaults.max_accepts),
        window_s=float(window),
        loopback_max_sockets=_non_negative_int(raw.get("loopback_max_sockets"), defaults.loopback_max_sockets),
        loopback_max_accepts=_non_negative_int(raw.get("loopback_max_accepts"), defaults.loopback_max_accepts),
    )


def is_local_peer(host: Optional[str]) -> bool:
    """Loopback, or no IP at all (a UNIX socket, an in-process test client): never a remote device."""
    if not host:
        return True
    try:
        return ipaddress.ip_address(host.split("%", 1)[0]).is_loopback
    except ValueError:
        return True


class _Peer:
    __slots__ = ("accepts", "open", "window_start")

    def __init__(self, now: float) -> None:
        self.open = 0
        self.window_start = now
        self.accepts = 0


class _Refusals:
    """Refusals in the current summary window: totals, by reason, and per peer."""
    __slots__ = ("by_peer", "by_reason", "start", "total")

    def __init__(self, start: float) -> None:
        self.start = start
        self.total = 0
        self.by_reason: dict[str, int] = {}
        self.by_peer: dict[str, list[int]] = {}  # peer -> [refused, open at last refusal]


def _daemon_timer(delay: float, fn: Callable[[], None]) -> None:
    timer = threading.Timer(delay, fn)
    timer.daemon = True
    timer.start()


class WSPeerAdmission:
    """Counts open sockets and recent accepts per peer. Thread-safe; every call is O(1) amortized.

    *flush_timer* ``(delay, fn)`` arranges for a window's refusal summary to be written when no later
    call comes to do it; the default is a daemon timer with the real clock and none with a test clock
    (call :meth:`flush_refusals`).
    """

    def __init__(self, limits: WSPeerLimits, *, clock: Callable[[], float] = time.monotonic,
                 flush_timer: Optional[Callable[[float, Callable[[], None]], Any]] = None) -> None:
        self.limits = limits
        self._clock = clock
        self._lock = threading.Lock()
        self._peers: dict[str, _Peer] = {}
        self._refusals: Optional[_Refusals] = None
        self._flush_timer = flush_timer if flush_timer is not None else (
            _daemon_timer if clock is time.monotonic else None)

    def admit(self, host: Optional[str]) -> Optional[str]:
        """Count one new socket from *host* and return ``None``, or return why it is refused (not counted)."""
        key = host or ""
        local = is_local_peer(host)
        max_sockets = self.limits.loopback_max_sockets if local else self.limits.max_sockets
        max_accepts = self.limits.loopback_max_accepts if local else self.limits.max_accepts
        now = self._clock()
        pending = self._refusals
        if pending is not None and now - pending.start >= self.limits.window_s:
            self.flush_refusals()  # the timer has not run (or there is none): close the old window first
        with self._lock:
            peer = self._peers.get(key)
            if peer is None:
                if len(self._peers) >= _PRUNE_AT:
                    self._prune(now)
                peer = self._peers[key] = _Peer(now)
            elif now - peer.window_start >= self.limits.window_s:
                peer.window_start, peer.accepts = now, 0
            if max_sockets and peer.open >= max_sockets:
                reason = "too_many_sockets"
            elif max_accepts and peer.accepts >= max_accepts:
                reason = "accept_rate"
            else:
                peer.open += 1
                peer.accepts += 1
                return None
            start_timer = self._count_refusal_locked(now, key, reason, peer.open)
        if start_timer and self._flush_timer is not None:
            self._flush_timer(self.limits.window_s + 0.05, self.flush_refusals)
        return reason

    def _count_refusal_locked(self, now: float, key: str, reason: str, open_now: int) -> bool:
        """Add one refusal to the current window; True when it opened a new window."""
        window = self._refusals
        opened = window is None
        if opened:
            window = self._refusals = _Refusals(now)
        window.total += 1
        window.by_reason[reason] = window.by_reason.get(reason, 0) + 1
        entry = window.by_peer.setdefault(key, [0, 0])
        entry[0] += 1
        entry[1] = open_now
        return opened

    def flush_refusals(self, *, force: bool = False) -> bool:
        """Write the summary of the refusal window once it has ended (any time with *force*); True if written."""
        with self._lock:
            window = self._refusals
            if window is None or (not force and self._clock() - window.start < self.limits.window_s):
                return False
            self._refusals = None
        top = sorted(window.by_peer.items(), key=lambda kv: kv[1][0], reverse=True)[:_SUMMARY_TOP_PEERS]
        _log.warning(
            "ws admission refused %d sockets in window_s=%g peers=%d reasons=%s top=%s max_sockets=%d "
            "max_accepts=%d", window.total, self.limits.window_s, len(window.by_peer),
            ",".join(f"{r}:{n}" for r, n in sorted(window.by_reason.items())),
            ",".join(f"{p or '?'}:{n}(open={o})" for p, (n, o) in top),
            self.limits.max_sockets, self.limits.max_accepts)
        return True

    def release(self, host: Optional[str]) -> None:
        key = host or ""
        with self._lock:
            peer = self._peers.get(key)
            if peer is None:
                return
            peer.open = max(0, peer.open - 1)
            if not peer.open and self._clock() - peer.window_start >= self.limits.window_s:
                del self._peers[key]

    def open_sockets(self, host: Optional[str]) -> int:
        with self._lock:
            peer = self._peers.get(host or "")
            return peer.open if peer is not None else 0

    def tracked_peers(self) -> int:
        with self._lock:
            return len(self._peers)

    def _prune(self, now: float) -> None:
        for key in [k for k, p in self._peers.items()
                    if not p.open and now - p.window_start >= self.limits.window_s]:
            del self._peers[key]


_admission: Optional[WSPeerAdmission] = None
_admission_lock = threading.Lock()


def admission() -> WSPeerAdmission:
    """The process's admission table, built from config on first use (read once, not per socket)."""
    global _admission
    if _admission is None:
        with _admission_lock:
            if _admission is None:
                try:
                    from hermes_cli.config import load_config_readonly
                    limits = limits_from_config(load_config_readonly())
                except Exception:  # health: allow BLE001 -- a broken config.yaml must not stop the listener; defaults apply
                    _log.debug("ws admission: config unreadable, using default limits", exc_info=True)
                    limits = WSPeerLimits()
                _admission = WSPeerAdmission(limits)
    return _admission


def reset_admission(limits: Optional[WSPeerLimits] = None) -> None:
    """Drop the table (tests); with *limits*, install a fresh one using them."""
    global _admission
    with _admission_lock:
        _admission = None if limits is None else WSPeerAdmission(limits)


def _scope_peer(scope: dict) -> Optional[str]:
    client = scope.get("client")
    return client[0] if client else None


@contextlib.contextmanager
def admitted(scope: dict) -> Iterator[bool]:
    """Count this ``/api/ws`` socket for its peer while the block runs; yields ``False`` when refused.

    The caller closes a refused socket with :data:`REFUSED_CLOSE_CODE` before accepting it. A socket
    an outer guard already counted passes (yields ``True``) without being counted twice.
    """
    if scope.get(ADMITTED_SCOPE_KEY):
        yield True
        return
    host = _scope_peer(scope)
    table = admission()
    if table.admit(host) is not None:
        yield False
        return
    scope[ADMITTED_SCOPE_KEY] = True
    try:
        yield True
    finally:
        table.release(host)
