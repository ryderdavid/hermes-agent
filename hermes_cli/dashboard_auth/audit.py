"""Audit log for dashboard-auth events: ``$HERMES_HOME/logs/dashboard-auth.log``, one JSON object
per line. Token-like fields are stripped before serialisation so refresh tokens / JWTs never
reach disk. Minimal import surface (no ``hermes_constants`` at import time) so early-loading
middleware can import it.

The file stays open between writes (reopened when it is rotated, removed or the profile changes), so
a burst of events costs no file descriptors (hermes-agent-m82.13: a socket storm once made 933 audit
writes fail with EMFILE). High-rate events (``_COALESCE_WINDOWS``) are coalesced per identical
event: the first is written at once, repeats within the window become one later line with a
``count``."""
from __future__ import annotations

import atexit
import datetime as _dt
import enum
import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, BinaryIO, Optional

_log = logging.getLogger(__name__)
_write_lock = threading.Lock()
_MAX_FIELD_LENGTH = 256
_TRUNCATION_MARKER = "...[truncated]"

# Size-based rotation matching hermes_logging's agent.log / errors.log convention
# (maxBytes=5MB, backupCount=3, stdlib RotatingFileHandler ``.1``/``.2``/``.3`` naming).
# Implemented locally (check-and-rename, stdlib only) rather than importing
# hermes_logging/_ManagedRotatingFileHandler: that would pull in hermes_constants
# (and lazily hermes_cli.config) and break this module's import-light guarantee —
# it is imported by middleware that runs very early in startup.
_MAX_BYTES = 5 * 1024 * 1024
_BACKUP_COUNT = 3

# Field names that must never appear in the log raw; matching kwargs are dropped.
_REDACTED_FIELDS: frozenset = frozenset({
    "access_token", "refresh_token", "code", "code_verifier",
    "state", "ticket", "cookie", "Authorization", "authorization"})


class AuditEvent(enum.Enum):
    """Event types; values are the literal ``event`` field on the JSON line."""
    LOGIN_START = "login_start"
    LOGIN_SUCCESS = "login_success"
    LOGIN_FAILURE = "login_failure"
    LOGOUT = "logout"
    REFRESH_SUCCESS = "refresh_success"
    REFRESH_FAILURE = "refresh_failure"
    REVOKE = "revoke"
    SESSION_VERIFY_FAILURE = "session_verify_failure"
    SESSION_REJECTED = "session_rejected"
    WS_TICKET_MINTED = "ws_ticket_minted"
    WS_TICKET_REJECTED = "ws_ticket_rejected"
    WS_TICKET_RATE_LIMITED = "ws_ticket_rate_limited"
    TOKEN_AUTH_SUCCESS = "token_auth_success"
    TOKEN_AUTH_FAILURE = "token_auth_failure"
    # RFC 8252 native-app (system-browser + loopback + PKCE) flow.
    NATIVE_AUTHORIZE_START = "native_authorize_start"
    NATIVE_CODE_ISSUED = "native_code_issued"
    NATIVE_TOKEN_SUCCESS = "native_token_success"
    NATIVE_TOKEN_FAILURE = "native_token_failure"


# Seconds over which repeats of one event (same fields) collapse into a single counted line.
_COALESCE_WINDOWS: dict[AuditEvent, float] = {
    AuditEvent.WS_TICKET_MINTED: 1.0,
    AuditEvent.WS_TICKET_RATE_LIMITED: 10.0,
}
# Distinct bursts tracked at once; past this, events are written uncoalesced.
_MAX_PENDING_BURSTS = 1024

# All below guarded by ``_write_lock``.
_fh: Optional[BinaryIO] = None
_fh_path: Optional[Path] = None
_fh_id: Optional[tuple[int, int]] = None  # (st_dev, st_ino) of the open file
_pending: dict[tuple[str, str, str], _Burst] = {}
_flush_timer: Optional[threading.Timer] = None


class _Burst:
    __slots__ = ("count", "deadline", "entry", "first_ts", "last_ts", "path")

    def __init__(self, entry: dict, deadline: float, path: Path) -> None:
        self.entry = entry  # the first event's line, without ``ts``
        self.path = path  # the count line goes where the first line went
        self.deadline = deadline
        self.first_ts = ""
        self.last_ts = ""
        self.count = 0  # repeats after the first (already written) line


def _resolve_log_path() -> Path:
    """Lazy leaf import: honours profile overrides + the native-Windows ``%LOCALAPPDATA%`` fallback."""
    from hermes_constants import get_hermes_home
    return get_hermes_home() / "logs" / "dashboard-auth.log"


def _bounded_value(value: Any) -> Any:
    """Bound strings, including nested values and non-JSON object representations."""
    if isinstance(value, dict):
        return {k: _bounded_value(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_bounded_value(v) for v in value]
    if not isinstance(value, (str, int, float, bool, type(None))):
        value = repr(value)
    if isinstance(value, str) and len(value) > _MAX_FIELD_LENGTH:
        return value[:_MAX_FIELD_LENGTH - len(_TRUNCATION_MARKER)] + _TRUNCATION_MARKER
    return value


def _close_locked() -> None:
    global _fh, _fh_path, _fh_id
    if _fh is not None:
        try:
            _fh.close()
        except OSError:
            pass
    _fh = _fh_path = _fh_id = None


def _rotate_if_needed(path: Path, pending_bytes: int) -> None:
    """Rotate ``path`` to ``.1``/…/``.<_BACKUP_COUNT>`` once appending *pending_bytes* would
    reach ``_MAX_BYTES``. Mirrors stdlib ``RotatingFileHandler``'s naming; must be called
    with ``_write_lock`` held. Rotation errors must not break the write path."""
    try:
        if path.stat().st_size + pending_bytes < _MAX_BYTES:
            return
    except OSError:
        return  # missing/vanished mid-check; the append itself surfaces real errors
    _close_locked()  # Windows cannot rename an open file; the next write reopens
    try:
        for i in range(_BACKUP_COUNT - 1, 0, -1):
            src = path.with_name(f"{path.name}.{i}")
            if src.exists():
                os.replace(src, path.with_name(f"{path.name}.{i + 1}"))
        os.replace(path, path.with_name(f"{path.name}.1"))
    except OSError:
        pass  # a log that cannot be rotated is still a working (if overlong) log


def _handle_locked(path: Path) -> BinaryIO:
    """The open append handle for *path*, reopened if the file was rotated or removed underneath it
    (its inode changed) or the log moved (another profile). Caller holds ``_write_lock``."""
    global _fh, _fh_path, _fh_id
    if _fh is not None:
        try:
            st = os.stat(path)
            current = _fh_path == path and (st.st_dev, st.st_ino) == _fh_id
        except OSError:
            current = False
        if not current:
            _close_locked()
    if _fh is None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(path, "ab", buffering=0)
        st = os.fstat(fh.fileno())
        _fh, _fh_path, _fh_id = fh, path, (st.st_dev, st.st_ino)
    return _fh


def _write_locked(entry: dict, path: Path) -> None:
    line_bytes = (json.dumps(entry, separators=(",", ":")) + "\n").encode("utf-8")
    _rotate_if_needed(path, len(line_bytes))
    try:
        _handle_locked(path).write(line_bytes)
    except OSError:
        _close_locked()  # start clean next time
        raise


def _flush_bursts_locked(now: Optional[float]) -> None:
    """Write the count line of every burst whose window ended (all of them when *now* is None)."""
    for key in [k for k, b in _pending.items() if now is None or b.deadline <= now]:
        burst = _pending.pop(key)
        if burst.count:
            _write_locked({"ts": burst.last_ts, **burst.entry, "count": burst.count,
                           "coalesced_since": burst.first_ts,
                           "coalesce_window_s": _COALESCE_WINDOWS.get(AuditEvent(burst.entry["event"]))},
                          burst.path)


def _schedule_flush_locked() -> None:
    """A daemon timer writes the last burst's count when no later event comes to do it."""
    global _flush_timer
    if _flush_timer is not None and _flush_timer.is_alive():
        return
    counted = [b.deadline for b in _pending.values() if b.count]
    if not counted:
        return
    _flush_timer = threading.Timer(max(0.0, min(counted) - time.monotonic()) + 0.05, _timer_flush)
    _flush_timer.daemon = True
    _flush_timer.start()


def _timer_flush() -> None:
    global _flush_timer
    try:
        with _write_lock:
            _flush_timer = None
            _flush_bursts_locked(time.monotonic())
            _schedule_flush_locked()
    except Exception as e:
        _log.warning("dashboard-auth audit log write failed: %s", e)


def flush() -> None:
    """Write every pending coalesced count now (shutdown, tests)."""
    try:
        with _write_lock:
            _flush_bursts_locked(None)
    except Exception as e:
        _log.warning("dashboard-auth audit log write failed: %s", e)


atexit.register(flush)


def audit_log(event: AuditEvent, **fields: Any) -> None:
    """Append one event; token-like fields dropped, log dir created, size-capped rotation
    (``_MAX_BYTES`` with ``_BACKUP_COUNT`` backups). Repeats of a ``_COALESCE_WINDOWS`` event with
    the same fields within its window are counted into one later line. Write failures are logged at
    WARNING but never raise — auth must not fail because the audit logger broke."""
    try:
        body = {"event": event.value,
                **{k: _bounded_value(v) for k, v in fields.items() if k not in _REDACTED_FIELDS}}
        ts = _dt.datetime.now(_dt.UTC).isoformat()
        now = time.monotonic()
        window = _COALESCE_WINDOWS.get(event)
        path = _resolve_log_path()
        with _write_lock:
            if _pending:
                _flush_bursts_locked(now)
            if window:
                key = (str(path), event.value, json.dumps(body, sort_keys=True, default=str))
                burst = _pending.get(key)
                if burst is not None:
                    if not burst.count:
                        burst.first_ts = ts
                    burst.count += 1
                    burst.last_ts = ts
                    _schedule_flush_locked()
                    return
                if len(_pending) < _MAX_PENDING_BURSTS:
                    _pending[key] = _Burst(body, now + window, path)
            _write_locked({"ts": ts, **body}, path)
    except Exception as e:
        _log.warning("dashboard-auth audit log write failed: %s", e)


def _reset_for_tests() -> None:
    """Close the handle and drop pending bursts without writing them."""
    global _flush_timer
    with _write_lock:
        if _flush_timer is not None:
            _flush_timer.cancel()
            _flush_timer = None
        _pending.clear()
        _close_locked()
