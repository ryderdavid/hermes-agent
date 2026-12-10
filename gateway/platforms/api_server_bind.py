"""Port-conflict handling for the API server's listener (the restart race on 8642).

A restart that follows another one closely could find the port still held, and the bind loop gave
up after ~2 s. The conflict was then marked non-retryable (#52132: a real conflict must not
retry forever), so the gateway stayed DEGRADED with no API server until someone restarted it
(2026-12-06: two deploys failed their 8-minute health check this way).

Now a conflict is handled in three steps:
- at startup, keep retrying the bind for up to :data:`BIND_WAIT_SECONDS`;
- for :data:`CONFLICT_RETRY_WINDOW_SECONDS` after the port was first found busy, mark the
  conflict retryable, so the reconnect watcher (30 s, then up to 300 s apart) binds as soon as
  the port frees;
- after that window, it is a real conflict: non-retryable, as before, so #52132 can't return.

The error names the process holding the port (``lsof``), so the next occurrence identifies it.
"""

from __future__ import annotations

import shutil
import subprocess
import time
from typing import Optional

BIND_WAIT_SECONDS = 15.0
CONFLICT_RETRY_WINDOW_SECONDS = 600.0
_first_conflict: dict[int, float] = {}


def bind_delay(attempt: int) -> float:
    """Pause before bind attempt ``attempt + 1``: 0.25 s, 0.5 s, ... capped at 2 s."""
    return min(0.25 * (attempt + 1), 2.0)


def conflict_is_retryable(port: int, now: Optional[float] = None) -> bool:
    """True while ``port`` has been busy for less than the retry window (first sighting starts it)."""
    now = time.monotonic() if now is None else now
    first = _first_conflict.setdefault(port, now)
    return now - first < CONFLICT_RETRY_WINDOW_SECONDS


def clear_conflict(port: int) -> None:
    """Forget an earlier conflict once the port was bound."""
    _first_conflict.pop(port, None)


def port_holders(port: int, timeout: float = 2.0) -> str:
    """``"pid 123 (python3), pid 456 (node)"`` for processes listening on ``port``; ``""`` if unknown."""
    lsof = shutil.which("lsof")
    if not lsof:
        return ""
    try:
        out = subprocess.run([lsof, "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-Fpc"], capture_output=True,
                             text=True, timeout=timeout, stdin=subprocess.DEVNULL, check=False).stdout
    except (OSError, subprocess.SubprocessError):
        return ""
    holders, pid = [], None
    for line in out.splitlines():
        if line.startswith("p"):
            pid = line[1:]
        elif line.startswith("c") and pid:
            holders.append(f"pid {pid} ({line[1:]})")
            pid = None
    return ", ".join(dict.fromkeys(holders))


def conflict_message(port: int, holders: str, retryable: bool) -> str:
    held = f" by {holders}" if holders else ""
    if retryable:
        minutes = int(CONFLICT_RETRY_WINDOW_SECONDS // 60)
        return (f"Port {port} is in use{held}; retrying for up to {minutes} minutes in case a previous "
                f"gateway is still releasing it.")
    return (f"Port {port} already in use{held}. Set platforms.api_server.port in config.yaml to a "
            f"different value, then `/platform resume api_server`.")
