"""Facts for a canvas's live cards (docs/ui-surfaces.md, part "Canvas").

A ``card`` element points at a real thing with ``ref``; what the card shows is read from that thing here,
never from the element. A fact is a reading: ``status``, optional ``title`` / ``detail`` / ``progress``,
``read_at`` and ``stale``. A thing that cannot be read gives its last good reading marked stale, or
``{"stale": true, "status": "unknown"}`` when there never was one. Reading never raises and never
changes what it reads.

Readers for threads and sessions need the gateway's live state and are passed in by
``tui_gateway/methods_canvas.py``; the readers for a file and a Beads issue are here.
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
import threading
import time
from datetime import UTC, datetime
from typing import Any, Callable

from .envelope import utc_now

logger = logging.getLogger("ui_surfaces")

STATUSES = ("running", "waiting", "done", "failed", "open", "closed", "unknown")
REF_KINDS = ("thread", "bead", "session", "artifact")
BEAD_TIMEOUT_SECONDS = 3.0
# A Beads reading is a child process: one answer serves every read inside this window.
BEAD_CACHE_SECONDS = 10.0
_BEAD_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}")
_BEAD_STATUS = {"open": "open", "in_progress": "running", "hooked": "running", "blocked": "waiting",
                "deferred": "waiting", "closed": "closed"}
_MAX_TEXT = 300

Reader = Callable[[str], "dict | None"]


def reading(status: str, *, title: Any = None, detail: Any = None, progress: Any = None) -> dict:
    """A good reading, without its time. Text is cut short; a progress outside 0 to 1 is left out."""
    out: dict[str, Any] = {}
    if isinstance(title, str) and title.strip():
        out["title"] = " ".join(title.split())[:_MAX_TEXT]
    out["status"] = status if status in STATUSES else "unknown"
    if isinstance(detail, str) and detail.strip():
        out["detail"] = " ".join(detail.split())[:_MAX_TEXT]
    if isinstance(progress, (int, float)) and not isinstance(progress, bool) and 0 <= progress <= 1:
        out["progress"] = progress
    return out


class FactBook:
    """Last good readings, kept in memory for the life of the gateway process."""

    def __init__(self, capacity: int = 2000) -> None:
        self._good: dict[tuple, tuple[float, dict]] = {}
        self._capacity, self._lock = capacity, threading.Lock()

    def recent(self, key: tuple, within: float) -> dict | None:
        with self._lock:
            held = self._good.get(key)
        return dict(held[1]) if held is not None and time.monotonic() - held[0] < within else None

    def settle(self, key: tuple, read: dict | None) -> dict:
        """The fact for *key*: *read* stamped now, or the last good one marked stale."""
        with self._lock:
            if read is not None:
                fact = {**read, "read_at": utc_now(), "stale": False}
                self._good.pop(key, None)
                self._good[key] = (time.monotonic(), fact)
                while len(self._good) > self._capacity:
                    self._good.pop(next(iter(self._good)))
                return dict(fact)
            held = self._good.get(key)
        return {**held[1], "stale": True} if held is not None else {"stale": True, "status": "unknown"}


def card_refs(document: dict) -> dict[str, tuple[str, str]]:
    """``element id -> (ref kind, ref id)`` for every card of a document."""
    refs = {}
    for element in document.get("elements", []):
        ref = element.get("ref") if element.get("kind") == "card" else None
        if isinstance(ref, dict) and isinstance(ref.get("kind"), str) and isinstance(ref.get("id"), str):
            refs[element["id"]] = (ref["kind"], ref["id"])
    return refs


def resolve(document: dict, readers: dict[str, Reader], book: FactBook, scope: str) -> dict[str, dict]:
    """Facts for every card of *document*. A ref kind with no reader, and a reader that fails, give a
    stale fact. *scope* keeps one conversation's last good readings apart from another's."""
    facts, read_now = {}, {}
    for element_id, ref in card_refs(document).items():
        if ref not in read_now:
            reader, got = readers.get(ref[0]), None
            if reader is not None:
                try:
                    got = reader(ref[1])
                except Exception:  # a card is a view: whatever went wrong reading, it shows stale
                    logger.debug("canvas fact reader failed kind=%s", ref[0] if ref[0] in REF_KINDS else "other",
                                 exc_info=True)
                    got = None
            read_now[ref] = book.settle((scope, *ref), got)
        facts[element_id] = dict(read_now[ref])
    return facts


def changed(previous: dict[str, dict], current: dict[str, dict]) -> dict[str, dict]:
    """The entries of *current* that differ from *previous* in anything but the time they were read."""
    def body(fact: dict | None):
        return None if fact is None else {key: value for key, value in fact.items() if key != "read_at"}
    return {key: fact for key, fact in current.items() if body(previous.get(key)) != body(fact)}


# ── readers that need nothing from the gateway ───────────────────────────────────────────────

def _size(count: int) -> str:
    for unit, scale in (("GB", 1 << 30), ("MB", 1 << 20), ("kB", 1 << 10)):
        if count >= scale:
            return f"{count / scale:.1f} {unit}"
    return f"{count} B"


def read_artifact(path: str, cwd: str | None) -> dict | None:
    """A file under the allowed roots: its name, size and modified time. Only ``stat`` is called."""
    from .canvas_paths import resolve_allowed
    real = resolve_allowed(path, cwd)
    if real is None or not real.exists():
        return None
    info = real.stat()
    modified = datetime.fromtimestamp(info.st_mtime, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    what = "folder" if real.is_dir() else _size(info.st_size)
    return reading("open", title=real.name, detail=f"{what}, modified {modified}")


def _bd_command() -> str | None:
    from hermes_platform.resolver import locate_command
    found = locate_command("bd").command
    return found[0] if found else None


def read_bead(bead_id: str, cwd: str | None, book: FactBook, *, run=subprocess.run, command=_bd_command) -> dict | None:
    """A Beads issue, read with ``bd show --id=<id> --json`` in *cwd*. ``None`` when ``bd`` is not
    installed, fails, takes too long or does not know the issue."""
    if not isinstance(bead_id, str) or not _BEAD_ID.fullmatch(bead_id):
        return None
    cache = ("bead-read", cwd or "", bead_id)
    if (held := book.recent(cache, BEAD_CACHE_SECONDS)) is not None:
        return {key: value for key, value in held.items() if key not in ("read_at", "stale")}
    if (bd := command()) is None:
        return None
    from tools.environments.local import served_profile_child_env
    try:
        done = run([bd, "show", f"--id={bead_id}", "--json"], cwd=cwd or None, capture_output=True, text=True,
                   timeout=BEAD_TIMEOUT_SECONDS, env=served_profile_child_env(), stdin=subprocess.DEVNULL)
        issue = json.loads(done.stdout) if done.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if isinstance(issue, list):
        issue = issue[0] if issue else None
    if not isinstance(issue, dict) or not isinstance(issue.get("status"), str):
        return None
    raw = issue["status"]
    detail = ", ".join(str(part) for part in (
        raw, issue.get("issue_type"), f"P{issue['priority']}" if isinstance(issue.get("priority"), int) else None) if part)
    read = reading(_BEAD_STATUS.get(raw, "unknown"), title=issue.get("title") or bead_id, detail=detail)
    book.settle(cache, read)
    return read
