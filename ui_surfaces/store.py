"""Surface storage in the session state database.

Two tables, ``ui_surfaces`` (one row per surface at its current revision) and ``ui_surface_revisions``
(a bounded history), plus ``ui_surface_actions`` (remembered ``request_id`` results) and a one-row version
table. The package owns them: ``migrate`` creates or upgrades them inside the caller's write transaction,
``downgrade`` drops them again (a row annotated ``display_kind: "ui_surface"`` then reads as an ordinary
tool row).

Surfaces belong to a CONVERSATION: the root of a stored session's compression lineage, so a surface
survives the session id rotating at a compaction. Every read takes the conversation and the surface id
together; a surface of another conversation is indistinguishable from a missing one.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Callable

from .envelope import CANVAS_ACTIONS, Surface, new_surface_id, utc_now
from .limits import (
    MAX_ACTION_RECORDS_PER_CONVERSATION, MAX_REVISIONS_PER_SURFACE, MAX_SURFACES_PER_CONVERSATION)

SCHEMA_VERSION = 3

_DELETE_TRIGGER = """CREATE TRIGGER ui_surfaces_session_deleted AFTER DELETE ON sessions BEGIN
            INSERT OR IGNORE INTO ui_surface_deleted (surface_id, conversation_id)
                SELECT surface_id, conversation_id FROM ui_surfaces WHERE conversation_id = old.id;
            DELETE FROM ui_surface_revisions WHERE surface_id IN
                (SELECT surface_id FROM ui_surfaces WHERE conversation_id = old.id);
            {extra}
            DELETE FROM ui_surface_actions WHERE conversation_id = old.id;
            DELETE FROM ui_surfaces WHERE conversation_id = old.id;
        END"""

# version -> (statements that reach it from the version below, statements that undo them)
_MIGRATIONS: dict[int, tuple[tuple[str, ...], tuple[str, ...]]] = {
    1: ((
        """CREATE TABLE ui_surfaces (
            surface_id TEXT PRIMARY KEY,
            conversation_id TEXT NOT NULL,
            name TEXT NOT NULL,
            renderer TEXT NOT NULL,
            renderer_version TEXT NOT NULL,
            catalog_id TEXT,
            revision INTEGER NOT NULL,
            title TEXT NOT NULL,
            fallback_text TEXT NOT NULL,
            status TEXT NOT NULL,
            actions TEXT NOT NULL,
            payload TEXT NOT NULL,
            anchor_tool_call_id TEXT,
            message_id INTEGER,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE (conversation_id, name))""",
        """CREATE TABLE ui_surface_revisions (
            surface_id TEXT NOT NULL,
            revision INTEGER NOT NULL,
            title TEXT NOT NULL,
            fallback_text TEXT NOT NULL,
            status TEXT NOT NULL,
            actions TEXT NOT NULL,
            payload TEXT NOT NULL,
            created_at TEXT NOT NULL,
            PRIMARY KEY (surface_id, revision))""",
        """CREATE TABLE ui_surface_actions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            conversation_id TEXT NOT NULL,
            request_id TEXT NOT NULL,
            surface_id TEXT NOT NULL,
            action TEXT NOT NULL,
            result TEXT NOT NULL,
            created_at TEXT NOT NULL,
            UNIQUE (conversation_id, request_id))""",
    ), (
        "DROP TABLE IF EXISTS ui_surface_actions",
        "DROP TABLE IF EXISTS ui_surface_revisions",
        "DROP TABLE IF EXISTS ui_surfaces",
    )),
    # A deleted session takes its conversation's surfaces with it. Every delete path of the state database
    # ends in ``DELETE FROM sessions``, so a trigger covers them all (delete, prune, retirement, repair)
    # with no hook in any of them. What it removed is noted, because the canvas images are files.
    2: ((
        """CREATE TABLE ui_surface_deleted (
            surface_id TEXT PRIMARY KEY,
            conversation_id TEXT NOT NULL)""",
        _DELETE_TRIGGER.format(extra=""),
    ), (
        "DROP TRIGGER IF EXISTS ui_surfaces_session_deleted",
        "DROP TABLE IF EXISTS ui_surface_deleted",
    )),
    # The owner's comments on a mock (``mock_comments``): numbered per mock and never reused, open until the
    # agent closes one with a reply. They are no part of a revision. The delete trigger learns the table.
    3: ((
        """CREATE TABLE ui_mock_comments (
            surface_id TEXT NOT NULL,
            n INTEGER NOT NULL,
            element_id TEXT NOT NULL,
            label TEXT NOT NULL,
            status TEXT NOT NULL,
            reply TEXT,
            created_at TEXT NOT NULL,
            resolved_at TEXT,
            PRIMARY KEY (surface_id, n))""",
        "DROP TRIGGER IF EXISTS ui_surfaces_session_deleted",
        _DELETE_TRIGGER.format(extra="DELETE FROM ui_mock_comments WHERE surface_id IN "
                                     "(SELECT surface_id FROM ui_surfaces WHERE conversation_id = old.id);"),
    ), (
        "DROP TRIGGER IF EXISTS ui_surfaces_session_deleted",
        _DELETE_TRIGGER.format(extra=""),
        "DROP TABLE IF EXISTS ui_mock_comments",
    )),
}

_COLUMNS = ("surface_id, conversation_id, name, renderer, renderer_version, catalog_id, revision, title, "
            "fallback_text, status, actions, payload, anchor_tool_call_id, message_id, created_at, updated_at")


class SurfaceLimitError(Exception):
    """The conversation already holds the most surfaces it may."""


class SurfaceRevisionConflict(Exception):
    """A write named a revision the surface is no longer at. ``revision`` is the stored one."""

    def __init__(self, revision: int) -> None:
        self.revision = revision
        super().__init__(revision)


def _current_version(conn: sqlite3.Connection) -> int:
    conn.execute("CREATE TABLE IF NOT EXISTS ui_surface_schema (version INTEGER NOT NULL)")
    row = conn.execute("SELECT version FROM ui_surface_schema").fetchone()
    return int(row[0]) if row else 0


def migrate(conn: sqlite3.Connection, target: int = SCHEMA_VERSION) -> int:
    """Bring the surface tables to *target* (0 removes them) inside the caller's transaction; returns the
    version it left. A store written by a newer build than this one is left as it is."""
    version = _current_version(conn)
    if version > SCHEMA_VERSION:
        return version
    while version < target:
        version += 1
        for statement in _MIGRATIONS[version][0]:
            conn.execute(statement)
    while version > target:
        for statement in _MIGRATIONS[version][1]:
            conn.execute(statement)
        version -= 1
    conn.execute("DELETE FROM ui_surface_schema")
    if version:
        conn.execute("INSERT INTO ui_surface_schema (version) VALUES (?)", (version,))
    else:
        conn.execute("DROP TABLE ui_surface_schema")
    return version


def downgrade(db, target: int = 0) -> int:
    """Undo the surface migrations down to *target* on *db* (a ``SessionDB``)."""
    return db._execute_write(lambda conn: migrate(conn, target))


def conversation_id(db, session_key: str) -> str:
    """The conversation a stored session belongs to: the root of its compression lineage. A session with
    no stored row yet (a draft chat) is its own conversation, which is also what its first row will be."""
    lineage = db.get_compression_lineage(db.get_compression_tip(session_key) or session_key)
    return lineage[0] if lineage else session_key


def _surface(row) -> Surface:
    return Surface(
        surface_id=row["surface_id"], conversation_id=row["conversation_id"], name=row["name"],
        renderer=row["renderer"], renderer_version=row["renderer_version"], catalog_id=row["catalog_id"],
        revision=row["revision"], title=row["title"], fallback_text=row["fallback_text"], status=row["status"],
        # A canvas's actions are the contract's, whatever an older build stored with it.
        actions=CANVAS_ACTIONS if row["renderer"] == "canvas" else tuple(json.loads(row["actions"])),
        payload=json.loads(row["payload"]),
        created_at=row["created_at"], updated_at=row["updated_at"], message_id=row["message_id"],
        anchor_tool_call_id=row["anchor_tool_call_id"])


# The kinds of request a client's ``request_id`` makes idempotent. They share one table and one per-
# conversation budget, and are stored as ``<kind>:<request id>``, so a reused id cannot answer one kind
# of call with another kind's record.
ACTION_KIND, APPLY_KIND, CREATE_KIND = "action", "canvas.apply", "canvas.create"


def _request_key(kind: str, request_id: str) -> str:
    return f"{kind}:{request_id}"


def _dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class SurfaceStore:
    """Surfaces of the conversations in one ``SessionDB``."""

    def __init__(self, db) -> None:
        self._db = db

    # ── reads ────────────────────────────────────────────────────────────────────────────────

    def _rows(self, sql: str, params: tuple) -> list:
        try:
            return self._db._read_all(sql, params)
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc):  # nothing was ever stored in this database
                return []
            raise

    def get(self, conversation: str, surface_id: str) -> Surface | None:
        rows = self._rows(f"SELECT {_COLUMNS} FROM ui_surfaces WHERE surface_id = ? AND conversation_id = ?",
                          (surface_id, conversation))
        return _surface(rows[0]) if rows else None

    def find_by_name(self, conversation: str, name: str) -> Surface | None:
        rows = self._rows(f"SELECT {_COLUMNS} FROM ui_surfaces WHERE conversation_id = ? AND name = ?",
                          (conversation, name))
        return _surface(rows[0]) if rows else None

    def list_for(self, conversation: str, *, with_payload: bool = True) -> list[Surface]:
        """The conversation's surfaces, oldest first. Without *with_payload* the payload column is not
        read at all (each surface's ``payload`` is ``{}``): a list that drops payloads must not load and
        parse up to 200 of them, 256 kB each."""
        columns = _COLUMNS if with_payload else _COLUMNS.replace(" payload,", " '{}' AS payload,")
        return [_surface(row) for row in self._rows(
            f"SELECT {columns} FROM ui_surfaces WHERE conversation_id = ? ORDER BY created_at, rowid",
            (conversation,))]

    def revisions(self, conversation: str, surface_id: str) -> list[int]:
        """Revision numbers still kept for a surface, oldest first."""
        return [row[0] for row in self._rows(
            "SELECT r.revision FROM ui_surface_revisions r JOIN ui_surfaces s ON s.surface_id = r.surface_id "
            "WHERE r.surface_id = ? AND s.conversation_id = ? ORDER BY r.revision", (surface_id, conversation))]

    def revision_payload(self, conversation: str, surface_id: str, revision: int) -> dict | None:
        """A surface's payload at a kept revision, or ``None`` once that revision is gone."""
        rows = self._rows(
            "SELECT r.payload FROM ui_surface_revisions r JOIN ui_surfaces s ON s.surface_id = r.surface_id "
            "WHERE r.surface_id = ? AND s.conversation_id = ? AND r.revision = ?", (surface_id, conversation, revision))
        return json.loads(rows[0]["payload"]) if rows else None

    def find_action(self, conversation: str, request_id: str, kind: str = ACTION_KIND) -> dict | None:
        """The remembered outcome of a request id of one *kind* (a surface action, a canvas batch, a canvas
        creation): ``{surface_id, action, result}``. The kinds share the table and not the ids: the same
        client id used for an action and for a canvas batch names two different records."""
        rows = self._rows("SELECT surface_id, action, result FROM ui_surface_actions WHERE conversation_id = ? "
                          "AND request_id = ?", (conversation, _request_key(kind, request_id)))
        if not rows:
            return None
        return {"surface_id": rows[0]["surface_id"], "action": rows[0]["action"],
                "result": json.loads(rows[0]["result"])}

    def deleted(self) -> list[tuple[str, str]]:
        """``(surface_id, conversation_id)`` of surfaces a session delete removed, whose files are still to go."""
        return [(row["surface_id"], row["conversation_id"]) for row in self._rows(
            "SELECT surface_id, conversation_id FROM ui_surface_deleted ORDER BY surface_id", ())]

    def forget_deleted(self, surface_ids: list[str]) -> None:
        self._write(lambda conn: conn.executemany(
            "DELETE FROM ui_surface_deleted WHERE surface_id = ?", [(one,) for one in surface_ids]))

    # ── writes ───────────────────────────────────────────────────────────────────────────────

    def _write(self, fn: Callable[[sqlite3.Connection], Any]) -> Any:
        def _do(conn):
            migrate(conn)
            return fn(conn)
        return self._db._execute_write(_do)

    @staticmethod
    def _select(conn, where: str, params: tuple):
        return conn.execute(f"SELECT {_COLUMNS} FROM ui_surfaces WHERE {where}", params).fetchone()

    @staticmethod
    def _record_revision(conn, surface: Surface) -> None:
        conn.execute(
            "INSERT OR REPLACE INTO ui_surface_revisions (surface_id, revision, title, fallback_text, status, "
            "actions, payload, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (surface.surface_id, surface.revision, surface.title, surface.fallback_text, surface.status,
             _dump(list(surface.actions)), _dump(surface.payload), surface.updated_at))
        conn.execute("DELETE FROM ui_surface_revisions WHERE surface_id = ? AND revision <= ?",
                     (surface.surface_id, surface.revision - MAX_REVISIONS_PER_SURFACE))

    def reserve_id(self, conversation: str, name: str) -> str:
        """The id a surface called *name* has in this conversation, or a fresh one for a new surface."""
        existing = self.find_by_name(conversation, name)
        return existing.surface_id if existing else new_surface_id()

    def save(self, conversation: str, surface_id: str, *, name: str, renderer: str, renderer_version: str,
             catalog_id: str | None, title: str, fallback_text: str, actions: tuple[str, ...], payload: dict,
             status: str = "ready", tool_call_id: str | None = None,
             expected_revision: int | None = None) -> Surface:
        """Create the conversation's surface *name*, or replace its content as the next revision. The row a
        surface is anchored to never changes: *tool_call_id* is recorded only when the surface is created.
        With *expected_revision*, an existing surface is replaced only while it is at that revision
        (:class:`SurfaceRevisionConflict` otherwise), checked inside the write."""
        def _do(conn):
            now = utc_now()
            row = self._select(conn, "conversation_id = ? AND name = ?", (conversation, name))
            if row is None:
                count = conn.execute("SELECT COUNT(*) FROM ui_surfaces WHERE conversation_id = ?",
                                     (conversation,)).fetchone()[0]
                if count >= MAX_SURFACES_PER_CONVERSATION:
                    raise SurfaceLimitError(conversation)
                conn.execute(
                    f"INSERT INTO ui_surfaces ({_COLUMNS}) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, NULL, ?, ?)",
                    (surface_id, conversation, name, renderer, renderer_version, catalog_id, title, fallback_text,
                     status, _dump(list(actions)), _dump(payload), tool_call_id, now, now))
            else:
                if expected_revision is not None and row["revision"] != expected_revision:
                    raise SurfaceRevisionConflict(row["revision"])
                conn.execute(
                    "UPDATE ui_surfaces SET renderer = ?, renderer_version = ?, catalog_id = ?, "
                    "revision = revision + 1, title = ?, fallback_text = ?, status = ?, actions = ?, payload = ?, "
                    "updated_at = ? WHERE surface_id = ?",
                    (renderer, renderer_version, catalog_id, title, fallback_text, status, _dump(list(actions)),
                     _dump(payload), now, row["surface_id"]))
            surface = _surface(self._select(conn, "conversation_id = ? AND name = ?", (conversation, name)))
            self._record_revision(conn, surface)
            return surface
        return self._write(_do)

    def set_status(self, conversation: str, surface_id: str, status: str, *,
                   payload: dict | None = None, expected: str | None = None) -> Surface | None:
        """Change a surface's status as its next revision; ``None`` when the conversation has no such
        surface, the surface unchanged when it already has that status. *payload*, when given, replaces
        the stored payload in the same revision (an answered form keeps what was submitted). With
        *expected*, the change is made only while the stored status is that one, checked inside the
        write: a reader acting on what it read a moment ago cannot undo a change made since."""
        def _do(conn):
            row = self._select(conn, "surface_id = ? AND conversation_id = ?", (surface_id, conversation))
            if row is None or row["status"] == status or (expected is not None and row["status"] != expected):
                return _surface(row) if row is not None else None
            conn.execute("UPDATE ui_surfaces SET status = ?, payload = ?, revision = revision + 1, updated_at = ? "
                         "WHERE surface_id = ?",
                         (status, row["payload"] if payload is None else _dump(payload), utc_now(), surface_id))
            surface = _surface(self._select(conn, "surface_id = ?", (surface_id,)))
            self._record_revision(conn, surface)
            return surface
        return self._write(_do)

    def remove(self, conversation: str, surface_id: str) -> Surface | None:
        """Mark a surface removed. Its row stays, so the transcript keeps its title and fallback text."""
        return self.set_status(conversation, surface_id, "removed")

    def set_anchor(self, conversation: str, surface_id: str, message_id: int) -> None:
        self._write(lambda conn: conn.execute(
            "UPDATE ui_surfaces SET message_id = ? WHERE surface_id = ? AND conversation_id = ?",
            (int(message_id), surface_id, conversation)))

    def record_action(self, conversation: str, request_id: str, surface_id: str, action: str, result: dict,
                      kind: str = ACTION_KIND) -> dict:
        """Remember the outcome of a request id of *kind* and return the outcome that stands: the first one
        stored."""
        request_id = _request_key(kind, request_id)

        def _do(conn):
            conn.execute(
                "INSERT OR IGNORE INTO ui_surface_actions (conversation_id, request_id, surface_id, action, "
                "result, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (conversation, request_id, surface_id, action, _dump(result), utc_now()))
            conn.execute(
                "DELETE FROM ui_surface_actions WHERE conversation_id = ? AND id NOT IN (SELECT id FROM "
                "ui_surface_actions WHERE conversation_id = ? ORDER BY id DESC LIMIT ?)",
                (conversation, conversation, MAX_ACTION_RECORDS_PER_CONVERSATION))
            stored = conn.execute("SELECT result FROM ui_surface_actions WHERE conversation_id = ? AND "
                                  "request_id = ?", (conversation, request_id)).fetchone()
            return json.loads(stored[0])
        return self._write(_do)
