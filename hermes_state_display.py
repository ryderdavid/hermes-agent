"""Out-of-turn display annotation of a stored message row: ``display_kind`` + ``display_metadata`` for a
row another writer already persisted (docs/ui-surfaces.md §6). Bound onto SessionDB through
``SessionMessagesMixin``. Display columns never reach a model: ``agent/turn_context.py`` pops
``PERSISTENCE_ONLY_MESSAGE_FIELDS`` from every request copy."""

from __future__ import annotations

from typing import Any, Optional

from hermes_state_common import _MERGE_DISPLAY_META, _placeholders

_VISIBLE = "(active = 1 OR compacted = 1)"


class SessionDisplayAnnotationMixin:
    """Row-addressed display annotation, scoped to the conversation the caller names."""

    def tool_result_row_ids(self, session_id: str, tool_call_id: str,
                            tool_names: tuple[str, ...] = ()) -> list[int]:
        """Ids of the visible ``tool`` rows answering *tool_call_id* in *session_id*'s compression lineage,
        oldest first (a compaction that carries the row forward leaves one per generation). With
        *tool_names*, only rows of those tools: a provider may hand out the same call id twice in one
        conversation, and the id alone would then also name another tool's result."""
        if not session_id or not tool_call_id:
            return []
        lineage = self._resume_lineage_ids(session_id)
        named = f" AND tool_name IN ({_placeholders(tool_names)})" if tool_names else ""
        rows = self._read_all(
            f"SELECT id FROM messages WHERE session_id IN ({_placeholders(lineage)}) AND role = 'tool' "
            f"AND tool_call_id = ?{named} AND {_VISIBLE} ORDER BY id", (*lineage, tool_call_id, *tool_names))
        return [row[0] for row in rows]

    def set_message_display(self, session_id: str, message_row_id: int, *, display_kind: str,
                            display_metadata: Optional[dict[str, Any]] = None) -> bool:
        """Set *display_kind* on one visible row of *session_id*'s compression lineage and merge
        *display_metadata* into what the row already carries (its keys win, ``None`` removes a key, so a
        reaction or a data-use mark another writer stored survives). ``role`` and ``content`` are not
        touched. A row that already carries exactly this is not written again (no transcript revision
        bump). False when the row is not part of that conversation."""
        if not session_id or message_row_id is None or not display_kind:
            return False
        lineage = self._resume_lineage_ids(session_id)
        scope = f"id = ? AND session_id IN ({_placeholders(lineage)}) AND {_VISIBLE}"
        row, patch = (int(message_row_id), *lineage), self._encode_display_metadata(display_metadata)

        # Asked on every surface list and tool completion: when the row already carries exactly this, there
        # is nothing to write and no write transaction is opened.
        same = self._read_all(
            f"SELECT display_kind IS ? AND display_metadata IS {_MERGE_DISPLAY_META} FROM messages WHERE {scope}",
            (display_kind, patch, *row))
        if same and same[0][0]:
            return True

        def _do(conn):
            if conn.execute(f"SELECT 1 FROM messages WHERE {scope}", row).fetchone() is None:
                return False
            conn.execute(
                f"UPDATE messages SET display_kind = ?, display_metadata = {_MERGE_DISPLAY_META} WHERE {scope} "
                f"AND (display_kind IS NOT ? OR display_metadata IS NOT {_MERGE_DISPLAY_META})",
                (display_kind, patch, *row, display_kind, patch))
            return True
        return self._execute_write(_do)

    def merge_message_display_metadata(self, session_id: str, message_row_id: int,
                                       display_metadata: dict[str, Any]) -> bool:
        """Merge *display_metadata* into one visible row of *session_id*'s lineage, leaving its
        ``display_kind`` (a surface anchor, say) as it is. Unchanged rows are not rewritten. False when
        the row is not part of that conversation."""
        if not session_id or message_row_id is None or not display_metadata:
            return False
        lineage = self._resume_lineage_ids(session_id)
        scope = f"id = ? AND session_id IN ({_placeholders(lineage)}) AND {_VISIBLE}"
        row, patch = (int(message_row_id), *lineage), self._encode_display_metadata(display_metadata)

        def _do(conn):
            if conn.execute(f"SELECT 1 FROM messages WHERE {scope}", row).fetchone() is None:
                return False
            conn.execute(
                f"UPDATE messages SET display_metadata = {_MERGE_DISPLAY_META} WHERE {scope} "
                f"AND display_metadata IS NOT {_MERGE_DISPLAY_META}", (patch, *row, patch))
            return True
        return self._execute_write(_do)

    def append_display_row(self, session_id: str, *, role: str, content: str, display_kind: str,
                           display_metadata: Optional[dict[str, Any]] = None) -> int:
        """Append a row that display reads show and no model read loads; returns its id. It is stored the
        way compaction archives a row (``active = 0, compacted = 1``): history, REST and search see it,
        the live transcript, its counters and every replay to a model do not. For something that
        belongs in the transcript's place but that nobody said (a canvas the user created in the app)."""
        import time

        from agent.message_metadata import stamp_message_uid
        from hermes_state_messages import _INSERT_MESSAGE_SQL
        msg = {"content": content, "display_kind": display_kind, "display_metadata": display_metadata}
        stamp_message_uid(msg)
        params = self._message_row_params(session_id, role, msg, None, time.time(), keep_reasoning=False)

        def _do(conn):
            row_id = conn.execute(_INSERT_MESSAGE_SQL, params).lastrowid
            conn.execute("UPDATE messages SET active = 0, compacted = 1 WHERE id = ?", (row_id,))
            return row_id
        return self._execute_write(_do)

