"""``kanban.threads`` / ``kanban.thread.transcript``: the Kanban cards a chat launched, read-only
(``gateway/session_kanban_threads.py``).

A client probes ``kanban.threads`` once per connection; an older owner answers ``-32601`` and the client
shows no Kanban rows. Neither method accepts a control: Kanban cards are never paused, steered or
stopped from a chat.
"""
from typing import Literal

from .base import Result
from .canonical_sessions import CanonicalSessionParams
from .registry import canonical_method


class KanbanThreadsParams(CanonicalSessionParams):
    # ``next_cursor`` of a previous page; omitted for the newest page.
    cursor: str | None = None
    limit: int = 50


class KanbanThreadRun(Result):
    run_id: int
    # The board's own run status: running | done | blocked | crashed | timed_out | failed | released.
    status: str
    outcome: str | None
    started_at: int
    ended_at: int | None
    # The run's summary, or its error when it ended without one; redacted and bounded.
    summary: str | None
    # ``kanban.thread.transcript`` can serve this run's worker transcript.
    transcript: bool


class KanbanThread(Result):
    task_id: str
    board: str
    # Redacted and bounded.
    title: str
    # ``queued`` covers triage, todo, scheduled and ready; only ``running`` is working.
    status: Literal['running', 'queued', 'blocked', 'review', 'done']
    board_status: str
    # The board's block kind (dependency, needs_input, capability, transient) while blocked.
    block_kind: str | None
    # The latest meaningful update: the block reason while blocked, else the newest worker note or summary.
    update: str | None
    update_kind: Literal['block', 'progress', 'result'] | None
    created_at: int
    updated_at: int
    current_run_id: int | None
    # Newest first, at most 10; ``runs_total`` counts every attempt.
    runs: list[KanbanThreadRun]
    runs_total: int


class KanbanThreadsResult(Result):
    session_id: str
    # Newest link first, one row per card, only cards this chat's own agent created.
    threads: list[KanbanThread]
    next_cursor: str | None


class KanbanThreadTranscriptParams(CanonicalSessionParams):
    board: str
    task_id: str
    # A run of the card; omitted: its newest run this owner admitted.
    run_id: int | None = None
    limit: int = 50


class KanbanTranscriptRow(Result):
    role: Literal['assistant']
    text: str
    timestamp: float | None


class KanbanThreadTranscriptResult(Result):
    session_id: str
    board: str
    task_id: str
    run_id: int | None
    # False for a card this chat did not launch, an unknown or foreign card or run, a run with no worker
    # transcript yet, or a run another owner admitted; all alike, with no rows.
    available: bool
    running: bool
    # The worker's replies, oldest first; redacted and bounded.
    rows: list[KanbanTranscriptRow]
    truncated: bool


canonical_method('kanban.threads', params=KanbanThreadsParams, result=KanbanThreadsResult,
                 doc="The Kanban cards this chat's own agent launched with `kanban_create`, newest first, read "
                     "only: title, status (`running`, `queued`, `blocked`, `review`, `done`), the latest update or "
                     "block reason and the newest runs. A card is linked only by the durable origin written when "
                     "it was created; titles, projects and task ids are never matched. `limit` 1-100 rows; pass "
                     "`next_cursor` for older ones. Refusals: invalid_params, not_found, permission_denied, "
                     "profile_mismatch.")
canonical_method('kanban.thread.transcript', params=KanbanThreadTranscriptParams,
                 result=KanbanThreadTranscriptResult,
                 doc="A linked card's worker transcript for one run (default: its newest run this owner admitted), "
                     "read only: the worker's newest `limit` (1-200) replies. Any card or run this chat cannot "
                     "read is `available: false`. Refusals: invalid_params, not_found, permission_denied, "
                     "profile_mismatch.")
