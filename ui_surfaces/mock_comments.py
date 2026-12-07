"""The owner's numbered comments on a mock (openspec mock-studio design MS6, MS7).

A comment is recorded open when the owner's message that carries it is delivered (``selection``), under the
number the app gave it. Numbers run per mock and are never reused, so a number names one comment for the
life of the mock; a reopened comment comes back under a new number. Only the agent's ``mock_edit``
``resolves`` closes a comment, with a one-line reply. Comments live beside the mock, never in a revision.
"""

from __future__ import annotations

from .envelope import utc_now
from .store import SurfaceStore, migrate

OPEN, DONE = "open", "done"


class CommentRefused(Exception):
    def __init__(self, code: str, message: str, **data) -> None:
        self.code, self.message, self.data = code, message, data
        super().__init__(code)


def _rows(store: SurfaceStore, conversation: str, surface_id: str) -> list:
    return store._rows(
        "SELECT c.n, c.element_id, c.label, c.status, c.reply FROM ui_mock_comments c JOIN ui_surfaces s "
        "ON s.surface_id = c.surface_id WHERE c.surface_id = ? AND s.conversation_id = ? ORDER BY c.n",
        (surface_id, conversation))


def comments(store: SurfaceStore, conversation: str, surface_id: str) -> list[dict]:
    """Every comment of a mock, by number: ``{n, element_id, label, status, reply?}``."""
    out = []
    for row in _rows(store, conversation, surface_id):
        one = {"n": row["n"], "element_id": row["element_id"], "label": row["label"], "status": row["status"]}
        if row["reply"] is not None:
            one["reply"] = row["reply"]
        out.append(one)
    return out


def open_numbers(store: SurfaceStore, conversation: str, surface_id: str) -> list[int]:
    return [row["n"] for row in _rows(store, conversation, surface_id) if row["status"] == OPEN]


def next_number(store: SurfaceStore, conversation: str, surface_id: str) -> int:
    rows = _rows(store, conversation, surface_id)
    return max((row["n"] for row in rows), default=0) + 1


def used_numbers(store: SurfaceStore, conversation: str, surface_id: str, numbers) -> list[int]:
    taken = {row["n"] for row in _rows(store, conversation, surface_id)}
    return sorted(set(numbers) & taken)


def record(store: SurfaceStore, conversation: str, surface_id: str, entries: list[tuple[int, str, str]]) -> int:
    """Record sent comments ``(n, element_id, label)`` as open; numbers already used are skipped (a retried
    send). Returns how many were new."""
    def _do(conn):
        migrate(conn)
        owner = conn.execute("SELECT 1 FROM ui_surfaces WHERE surface_id = ? AND conversation_id = ?",
                             (surface_id, conversation)).fetchone()
        if owner is None:
            return 0
        now, added = utc_now(), 0
        for n, element_id, label in entries:
            cursor = conn.execute(
                "INSERT OR IGNORE INTO ui_mock_comments (surface_id, n, element_id, label, status, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)", (surface_id, n, element_id, label, OPEN, now))
            added += cursor.rowcount
        return added
    return store._db._execute_write(_do)


def check_resolves(store: SurfaceStore, conversation: str, surface_id: str, numbers: list[int]) -> None:
    """Refuse when a number is not an open comment of this mock, naming the open ones."""
    open_now = open_numbers(store, conversation, surface_id)
    if unknown := [n for n in numbers if n not in open_now]:
        listed = ", ".join(map(str, open_now)) or "none"
        raise CommentRefused("unknown_comment", f"Comment {', '.join(map(str, unknown))} is not an open comment on "
                             f"this mock. Open comments: {listed}. Nothing was applied.",
                             unknown=unknown, open_comments=open_now)


def resolve(store: SurfaceStore, conversation: str, surface_id: str, resolves: list[dict]) -> list[dict]:
    """Close each ``{n, reply}`` that is still open; returns the ones closed."""
    def _do(conn):
        migrate(conn)
        now, closed = utc_now(), []
        for entry in resolves:
            cursor = conn.execute(
                "UPDATE ui_mock_comments SET status = ?, reply = ?, resolved_at = ? WHERE surface_id = ? AND n = ? "
                "AND status = ?", (DONE, entry["reply"], now, surface_id, entry["n"], OPEN))
            if cursor.rowcount:
                closed.append({"n": entry["n"], "reply": entry["reply"]})
        return closed
    return store._db._execute_write(_do)
