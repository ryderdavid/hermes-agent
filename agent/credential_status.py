"""Credential-slot status from real use (keys-settings D3): what the last call or test of a key's
owner showed. Owners are ``"mcp_server:<name>"``, ``"provider:<id>"`` or ``"plugin:<id>"``.

Never holds a key: only when the owner last succeeded, when it was last checked, and the class of
the last authentication error (``http_401``, ``http_403``, ``provider_auth``, ``oauth``), never an
error body. Kept in memory and in ``<HERMES_HOME>/credential_status.json`` so a restart keeps the
history; the file is rewritten when the state changes, or at most once a minute for ``last_used``.
"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

FILENAME = "credential_status.json"
_PERSIST_EVERY = 60.0
_lock = threading.Lock()
_records: dict[str, dict[str, dict[str, Any]]] = {}  # home -> owner -> record
_persisted_at: dict[str, float] = {}


def _home(home: Optional[Path | str]) -> Path:
    if home is not None:
        return Path(home)
    from hermes_constants import get_hermes_home
    return Path(get_hermes_home())


def _loaded(home: Path) -> dict[str, dict[str, Any]]:
    key = str(home)
    if key not in _records:
        from utils import read_json_or_empty
        data = read_json_or_empty(home / FILENAME)
        owners = data.get("owners") if isinstance(data, dict) else None
        _records[key] = {k: dict(v) for k, v in (owners or {}).items() if isinstance(v, dict)}
    return _records[key]


def _persist(home: Path, force: bool) -> None:
    key = str(home)
    now = time.monotonic()
    if not force and now - _persisted_at.get(key, 0.0) < _PERSIST_EVERY:
        return
    _persisted_at[key] = now
    try:
        from utils import atomic_json_write
        atomic_json_write(home / FILENAME, {"owners": _records.get(key, {})})
    except Exception:
        logger.debug("credential status: not persisted", exc_info=True)


def _record(owner: str, *, ok: Optional[bool], error_class: Optional[str], checked: bool,
            home: Optional[Path | str]) -> None:
    path = _home(home)
    now = time.time()
    with _lock:
        owners = _loaded(path)
        rec = owners.setdefault(owner, {})
        before = (rec.get("ok"), rec.get("error_class"))
        if ok is not None:
            rec["ok"] = ok
            rec["error_class"] = None if ok else error_class
            rec["last_used"] = now
        if checked:
            rec["last_checked"] = now
        _persist(path, force=checked or before != (rec.get("ok"), rec.get("error_class")))


def record_success(owner: str, *, checked: bool = False, home: Optional[Path | str] = None) -> None:
    """The owner's call (or test, with ``checked``) was accepted."""
    _record(owner, ok=True, error_class=None, checked=checked, home=home)


def record_auth_failure(owner: str, error_class: str, *, checked: bool = False,
                        home: Optional[Path | str] = None) -> None:
    """The owner's call (or test) got an authentication error of ``error_class``."""
    _record(owner, ok=False, error_class=error_class, checked=checked, home=home)


def record_checked(owner: str, *, home: Optional[Path | str] = None) -> None:
    """A test ran but was inconclusive (owner unreachable): only ``last_checked`` moves."""
    _record(owner, ok=None, error_class=None, checked=True, home=home)


def record_safely(fn, *args, **kwargs) -> None:
    """Call a ``record_*`` from a hot path (MCP calls): status bookkeeping must never break a call."""
    try:
        fn(*args, **kwargs)
    except Exception:
        logger.debug("credential status: record failed", exc_info=True)


def get(owner: str, *, home: Optional[Path | str] = None) -> dict[str, Any]:
    """``{ok, error_class, last_used, last_checked}`` for the owner; empty when nothing is known."""
    with _lock:
        return dict(_loaded(_home(home)).get(owner, {}))


def reset(owner: str, *, home: Optional[Path | str] = None) -> None:
    """Forget the owner's history (a replaced key starts untested)."""
    path = _home(home)
    with _lock:
        if _loaded(path).pop(owner, None) is not None:
            _persist(path, force=True)


def error_class_for(exc: BaseException) -> Optional[str]:
    """``http_401`` / ``http_403`` for an HTTP auth refusal, ``oauth`` for an OAuth failure, else None.
    Looks only at the status code and exception type, never at the message."""
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if status in (401, 403):
        return f"http_{status}"
    name = type(exc).__name__
    if name in ("UnauthorizedError", "OAuthNonInteractiveError", "OAuthFlowError", "OAuthTokenError"):
        return "oauth"
    return None


def clear_memory() -> None:
    """Tests: drop the in-memory records (the file stays)."""
    with _lock:
        _records.clear()
        _persisted_at.clear()
