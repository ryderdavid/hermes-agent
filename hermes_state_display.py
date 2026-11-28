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
        touched. False when the row is not part of that conversation."""
        if not session_id or message_row_id is None or not display_kind:
            return False
        lineage = self._resume_lineage_ids(session_id)
        patch = self._encode_display_metadata(display_metadata)

        def _do(conn):
            return conn.execute(
                f"UPDATE messages SET display_kind = ?, display_metadata = {_MERGE_DISPLAY_META} "
                f"WHERE id = ? AND session_id IN ({_placeholders(lineage)}) AND {_VISIBLE}",
                (display_kind, patch, int(message_row_id), *lineage)).rowcount > 0
        return self._execute_write(_do)
