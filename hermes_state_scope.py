"""Durable per-session project scope persistence for SessionDB.

Plain mixin for ``hermes_state.SessionDB`` (no ``__init__``/state of its own).
Must never import ``hermes_state`` at module level (cycle).
"""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from typing import Any, Iterable, Optional

from agent.session_scope import (
    SCOPE_PROTOCOL_VERSION,
    ScopeRevisionConflictError,
    canonical_path,
)

_SELECT_SCOPE_COLS = (
    "session_id, mode, project_id, project_name, allowed_roots_json, "
    "scratch_dir, revision, creation_mode, legacy_ambiguous, idempotency_key, updated_at"
)


def _decode_scope_row(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    data = dict(row)
    raw_roots = data.get("allowed_roots_json") or "[]"
    try:
        roots = json.loads(raw_roots) if isinstance(raw_roots, str) else list(raw_roots)
        if not isinstance(roots, list):
            roots = []
    except (ValueError, TypeError):
        roots = []
    return {
        "session_id": str(data["session_id"]),
        "mode": str(data.get("mode") or "unscoped"),
        "project_id": data.get("project_id") or None,
        "project_name": data.get("project_name") or None,
        "allowed_roots": [str(r) for r in roots if r],
        "scratch_dir": data.get("scratch_dir") or None,
        "revision": int(data.get("revision") or 0),
        "creation_mode": str(data.get("creation_mode") or "standard"),
        "legacy_ambiguous": bool(data.get("legacy_ambiguous")),
        "idempotency_key": data.get("idempotency_key") or None,
        "updated_at": float(data.get("updated_at") or 0.0),
        "protocol_version": SCOPE_PROTOCOL_VERSION,
    }


def _normalize_roots(roots: Iterable[str] | None) -> list[str]:
    out: list[str] = []
    for item in roots or ():
        if not item:
            continue
        norm = canonical_path(str(item))
        if norm not in out:
            out.append(norm)
    return out


def _read_scope_on_conn(conn: sqlite3.Connection, session_id: str) -> Optional[dict[str, Any]]:
    row = conn.execute(
        f"SELECT {_SELECT_SCOPE_COLS} FROM session_scopes WHERE session_id = ?",
        (session_id,),
    ).fetchone()
    return _decode_scope_row(row) if row is not None else None


def _read_scope_by_idem_on_conn(conn: sqlite3.Connection, idempotency_key: str) -> Optional[dict[str, Any]]:
    row = conn.execute(
        f"SELECT {_SELECT_SCOPE_COLS} FROM session_scopes WHERE idempotency_key = ?",
        (idempotency_key,),
    ).fetchone()
    return _decode_scope_row(row) if row is not None else None


def _resolve_scope_on_conn(conn: sqlite3.Connection, session_id: str) -> Optional[dict[str, Any]]:
    existing = _read_scope_on_conn(conn, session_id)
    if existing is not None:
        return existing
    sess_row = conn.execute(
        "SELECT id, cwd, archived FROM sessions WHERE id = ?",
        (session_id,),
    ).fetchone()
    if sess_row is None:
        return None
    has_legacy_cwd = bool((sess_row["cwd"] or "").strip())
    return {
        "session_id": str(sess_row["id"]),
        "mode": "unscoped",
        "project_id": None,
        "project_name": None,
        "allowed_roots": [],
        "scratch_dir": None,
        "revision": 0,
        "creation_mode": "legacy",
        "legacy_ambiguous": has_legacy_cwd,
        "idempotency_key": None,
        "updated_at": 0.0,
        "protocol_version": SCOPE_PROTOCOL_VERSION,
    }


class SessionScopeMixin:
    """Durable project scope storage, idempotent draft binding, and atomic transitions."""

    def get_session_scope(self, session_id: str) -> Optional[dict[str, Any]]:
        if not session_id:
            return None
        with self._read_ctx() as conn:
            return _read_scope_on_conn(conn, session_id)

    def project_scope_ids(self) -> dict[str, str]:
        """``session_id -> project_id`` for every session bound to a project (hermes-agent-yqk).
        The project tree uses it so a bound chat lands in its project whatever its cwd."""
        with self._read_ctx() as conn:
            rows = conn.execute(
                "SELECT session_id, project_id FROM session_scopes"
                " WHERE mode = 'project' AND project_id IS NOT NULL AND project_id != ''"
            ).fetchall()
        return {str(r[0]): str(r[1]) for r in rows}

    def get_session_scope_by_idempotency(self, idempotency_key: str) -> Optional[dict[str, Any]]:
        key = (idempotency_key or "").strip()
        if not key:
            return None
        with self._read_ctx() as conn:
            return _read_scope_by_idem_on_conn(conn, key)

    def resolve_session_scope(self, session_id: str) -> Optional[dict[str, Any]]:
        """Authoritative scope for *session_id*; synthesizes legacy unscoped state for older rows."""
        if not session_id:
            return None
        with self._read_ctx() as conn:
            return _resolve_scope_on_conn(conn, session_id)

    def create_or_get_session_scope(
        self,
        session_id: str,
        *,
        mode: str = "unscoped",
        project_id: Optional[str] = None,
        project_name: Optional[str] = None,
        allowed_roots: Optional[Iterable[str]] = None,
        scratch_dir: Optional[str] = None,
        creation_mode: str = "standard",
        idempotency_key: Optional[str] = None,
        legacy_ambiguous: bool = False,
    ) -> tuple[dict[str, Any], bool]:
        """Atomically persist initial scope or converge on an existing ``idempotency_key``."""
        norm_roots = _normalize_roots(allowed_roots)
        idem = (idempotency_key or "").strip() or None
        now = time.time()

        def _op(conn: sqlite3.Connection) -> tuple[dict[str, Any], bool]:
            if idem is not None:
                found = _read_scope_by_idem_on_conn(conn, idem)
                if found is not None:
                    return found, False
            existing = _read_scope_on_conn(conn, session_id)
            if existing is not None:
                return existing, False
            conn.execute(
                """INSERT INTO session_scopes (
                       session_id, mode, project_id, project_name, allowed_roots_json,
                       scratch_dir, revision, creation_mode, legacy_ambiguous,
                       idempotency_key, updated_at
                   ) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?)""",
                (
                    session_id,
                    mode,
                    project_id,
                    project_name,
                    json.dumps(norm_roots),
                    canonical_path(scratch_dir) if scratch_dir else None,
                    creation_mode,
                    1 if legacy_ambiguous else 0,
                    idem,
                    now,
                ),
            )
            created = _read_scope_on_conn(conn, session_id)
            assert created is not None
            return created, True

        return self._execute_write(_op)

    def update_session_scratch(self, session_id: str, scratch_dir: str) -> Optional[dict[str, Any]]:
        """Persist the lazily allocated private scratch path for *session_id*."""
        real_scratch = canonical_path(scratch_dir)
        now = time.time()

        def _op(conn: sqlite3.Connection) -> Optional[dict[str, Any]]:
            existing = _read_scope_on_conn(conn, session_id)
            if existing is None:
                conn.execute(
                    """INSERT INTO session_scopes (
                           session_id, mode, project_id, project_name, allowed_roots_json,
                           scratch_dir, revision, creation_mode, legacy_ambiguous,
                           idempotency_key, updated_at
                       ) VALUES (?, 'unscoped', NULL, NULL, '[]', ?, 1, 'standard', 0, NULL, ?)""",
                    (session_id, real_scratch, now),
                )
            else:
                conn.execute(
                    "UPDATE session_scopes SET scratch_dir = ?, updated_at = ? WHERE session_id = ?",
                    (real_scratch, now, session_id),
                )
            return _read_scope_on_conn(conn, session_id)

        return self._execute_write(_op)

    def transition_session_scope(
        self,
        session_id: str,
        *,
        mode: str,
        project_id: Optional[str] = None,
        project_name: Optional[str] = None,
        allowed_roots: Optional[Iterable[str]] = None,
        expected_revision: Optional[int] = None,
        cwd: Optional[str] = None,
        git_branch: Optional[str] = None,
        git_repo_root: Optional[str] = None,
        actor: str = "owner",
        reason: str = "switch",
        emit_transcript_event: bool = True,
    ) -> dict[str, Any]:
        """Atomically update canonical scope, bump revision, update cwd/git meta, and record one transcript event."""
        norm_roots = _normalize_roots(allowed_roots)
        now = time.time()

        def _op(conn: sqlite3.Connection) -> dict[str, Any]:
            current = _resolve_scope_on_conn(conn, session_id)
            current_rev = int(current["revision"]) if current is not None else 0
            if expected_revision is not None and int(expected_revision) != current_rev:
                raise ScopeRevisionConflictError(
                    f"Scope revision conflict for session {session_id}: expected {expected_revision}, actual {current_rev}",
                    details={
                        "session_id": session_id,
                        "expected_revision": expected_revision,
                        "actual_revision": current_rev,
                        "scope": current,
                    },
                )
            next_rev = current_rev + 1
            prev_project_id = current.get("project_id") if current else None
            prev_project_name = current.get("project_name") if current else None
            prev_mode = current.get("mode") if current else "unscoped"
            scratch_dir = current.get("scratch_dir") if current else None
            creation_mode = (current.get("creation_mode") if current else None) or "standard"
            idem = current.get("idempotency_key") if current else None

            if _read_scope_on_conn(conn, session_id) is None:
                conn.execute(
                    """INSERT INTO session_scopes (
                           session_id, mode, project_id, project_name, allowed_roots_json,
                           scratch_dir, revision, creation_mode, legacy_ambiguous,
                           idempotency_key, updated_at
                       ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)""",
                    (
                        session_id,
                        mode,
                        project_id,
                        project_name,
                        json.dumps(norm_roots),
                        scratch_dir,
                        next_rev,
                        creation_mode,
                        idem,
                        now,
                    ),
                )
            else:
                conn.execute(
                    """UPDATE session_scopes
                       SET mode = ?, project_id = ?, project_name = ?, allowed_roots_json = ?,
                           revision = ?, legacy_ambiguous = 0, updated_at = ?
                       WHERE session_id = ?""",
                    (
                        mode,
                        project_id,
                        project_name,
                        json.dumps(norm_roots),
                        next_rev,
                        now,
                        session_id,
                    ),
                )

            has_session_row = conn.execute(
                "SELECT 1 FROM sessions WHERE id = ?", (session_id,)
            ).fetchone() is not None
            if has_session_row and cwd is not None:
                conn.execute(
                    """UPDATE sessions
                       SET cwd = ?, git_branch = ?, git_repo_root = ?,
                           git_metadata_generation = COALESCE(git_metadata_generation, 0) + 1
                       WHERE id = ?""",
                    (cwd, git_branch, git_repo_root, session_id),
                )

            transcript_event: Optional[dict[str, Any]] = None
            if emit_transcript_event and has_session_row:
                label = project_name or project_id or ("Unassigned" if mode != "project" else "Project")
                prev_label = prev_project_name or prev_project_id or "Unassigned"
                if prev_mode != "project" and mode == "project":
                    summary = f"Project bound to {label} (revision {next_rev})."
                elif mode == "project":
                    summary = f"Project switched from {prev_label} to {label} (revision {next_rev})."
                else:
                    summary = f"Project unassigned (from {prev_label}, revision {next_rev})."
                meta = {
                    "kind": "scope_transition",
                    "reason": reason,
                    "actor": actor,
                    "from_mode": prev_mode,
                    "from_project_id": prev_project_id,
                    "from_project_name": prev_project_name,
                    "to_mode": mode,
                    "to_project_id": project_id,
                    "to_project_name": project_name,
                    "revision": next_rev,
                }
                msg_uid = f"scope-{uuid.uuid4().hex[:16]}"
                cur = conn.execute(
                    """INSERT INTO messages (
                           session_id, role, content, timestamp, display_kind,
                           display_metadata, message_uid
                       ) VALUES (?, 'system', ?, ?, 'scope_transition', ?, ?)""",
                    (session_id, summary, now, json.dumps(meta), msg_uid),
                )
                transcript_event = {
                    "row_id": int(cur.lastrowid or 0),
                    "message_uid": msg_uid,
                    "content": summary,
                    "display_kind": "scope_transition",
                    "display_metadata": meta,
                    "timestamp": now,
                }

            updated = _read_scope_on_conn(conn, session_id)
            assert updated is not None
            return {"scope": updated, "transcript_event": transcript_event}

        return self._execute_write(_op)
