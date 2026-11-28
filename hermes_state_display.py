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

    def tool_result_row_ids(self, session_id: str, tool_call_id: str) -> list[int]:
        """Ids of the visible ``tool`` rows answering *tool_call_id* in *session_id*'s compression lineage,
        oldest first (a compaction that carries the row forward leaves one per generation)."""
        if not session_id or not tool_call_id:
            return []
        lineage = self._resume_lineage_ids(session_id)
        rows = self._read_all(
            f"SELECT id FROM messages WHERE session_id IN ({_placeholders(lineage)}) AND role = 'tool' "
            f"AND tool_call_id = ? AND {_VISIBLE} ORDER BY id", (*lineage, tool_call_id))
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

        def _do(conn):
            if conn.execute(f"SELECT 1 FROM messages WHERE {scope}", row).fetchone() is None:
                return False
            conn.execute(
                f"UPDATE messages SET display_kind = ?, display_metadata = {_MERGE_DISPLAY_META} WHERE {scope} "
                f"AND (display_kind IS NOT ? OR display_metadata IS NOT {_MERGE_DISPLAY_META})",
                (display_kind, patch, *row, display_kind, patch))
            return True
        return self._execute_write(_do)
