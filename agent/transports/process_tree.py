"""Process-tree teardown shared by the external agent runtimes (Codex app-server, Antigravity ACP).

Both runtimes own stdio children that may spawn their own descendants in separate process groups.
Once the root exits those descendants reparent and a parent walk can no longer find them, so the
descendants are snapshotted BEFORE the root is retired and the proven identities (PID + create time)
are swept afterwards (parent-first rule, tools/AGENTS.md).
"""

from __future__ import annotations

import contextlib
import logging
from typing import Any

logger = logging.getLogger(__name__)


def snapshot_descendants(pid: int) -> list[Any]:
    """psutil handles for ``pid``'s current descendants ([] when psutil is unavailable)."""
    try:
        import psutil
        return psutil.Process(int(pid)).children(recursive=True)
    except Exception:
        return []


def reap_snapshotted(descendants: list[Any], timeout: float = 1.0) -> None:
    """SIGTERM the snapshotted descendants (deepest first), then SIGKILL survivors after a
    bounded wait. psutil identity checks make a recycled PID a no-op."""
    if not descendants:
        return
    import psutil
    live = []
    for child in reversed(descendants):
        with contextlib.suppress(Exception):
            if child.is_running():
                child.terminate()
                live.append(child)
    try:
        _, alive = psutil.wait_procs(live, timeout=timeout)
    except psutil.Error:
        logger.debug("process tree: wait_procs failed; force-killing the snapshot", exc_info=True)
        alive = live
    for child in alive:
        with contextlib.suppress(Exception):
            child.kill()
