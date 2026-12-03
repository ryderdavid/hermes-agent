"""Run cards: trusted run membership for epic-run Kanban cards (hermes-agent-dkt.16).

Design Decisions 6 and 12 of ``beads-epic-runner``. A card is a **run card** only when
the run created it: :func:`create_run_card` creates the task and links it to its
required issue (``epic_run_requirements.task_id``) in one write transaction, with the
originating chat's ``chat_origin`` event. Nothing a worker can call writes that link,
and the link only ever names a task the same transaction created, so a worker cannot
make a card (its own, or one it made) into a run card.

Run cards hand off through the run handoff (:data:`RUN_HANDOFF_TOOL`): they and their
delegated children never call ``kanban_create`` or ``kanban_complete``
(``tools/kanban_tools.py`` refuses both), and the worker prompt, recovery prompt and
goal finalizer point them to the handoff instead.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any, Optional

# Stable name of the run handoff tool. Its implementation is hermes-agent-dkt.17 (task 3.2).
# Must match the registered tool name in tools/run_worker_policy.py.
RUN_HANDOFF_TOOL = "epic_run_handoff"

RUN_HANDOFF_POINTER = (
    f"This card belongs to an epic run: end your attempt with the run handoff "
    f"(`{RUN_HANDOFF_TOOL}`), and report follow-up work or other discoveries in that "
    "handoff. The runner commits your changes, verifies them and moves the card."
)


def run_membership(conn: sqlite3.Connection, task_id: Optional[str]) -> Optional[sqlite3.Row]:
    """``(run_id, issue_id, run_status)`` of the run that created ``task_id``, or None.

    A board without run tables has no run cards.
    """
    if not task_id:
        return None
    try:
        return conn.execute(
            "SELECT r.run_id AS run_id, r.issue_id AS issue_id, e.status AS run_status "
            "FROM epic_run_requirements r JOIN epic_runs e ON e.id = r.run_id "
            "WHERE r.task_id = ? ORDER BY r.id DESC LIMIT 1",
            (str(task_id),),
        ).fetchone()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):
            return None
        raise


def card_attempt(conn: sqlite3.Connection, task_id: str, run_id: Optional[int]) -> Optional[int]:
    """The card's own number for attempt ``run_id`` (hermes-agent-dkt.54): 1 for its first attempt,
    2 for its second, and so on. ``run_id`` is the board-wide ``task_runs`` id, which stays the
    attempt's identity inside Hermes; this number is what the owner sees and what names its
    checkout. None when ``run_id`` is None or is not an attempt of the card."""
    if run_id is None:
        return None
    count, mine = conn.execute(
        "SELECT COUNT(*), MAX(id = ?) FROM task_runs WHERE task_id = ? AND id <= ?",
        (int(run_id), str(task_id), int(run_id)),
    ).fetchone()
    return int(count) if mine else None


def is_run_card(task_id: Optional[str], *, db_path: Optional[str] = None) -> bool:
    """Best-effort read-only membership check for prompt selection.

    Reads ``db_path`` (default: this process's board, ``HERMES_KANBAN_DB`` for a worker)
    without creating or migrating it. Any failure reads as "not a run card": prompts are
    guidance only, and the tool refusals do the enforcing.
    """
    if not task_id:
        return False
    try:
        if db_path:
            path = Path(db_path)
        else:
            from hermes_cli.kanban_db import kanban_db_path
            path = kanban_db_path()
        if not path.is_file():
            return False
        conn = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            return run_membership(conn, task_id) is not None
        finally:
            conn.close()
    except Exception:
        return False


def create_run_card(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    issue_id: str,
    title: str,
    body: Optional[str] = None,
    assignee: Optional[str] = None,
    **task_fields: Any,
) -> str:
    """Create the card for a run's required issue; return its task id.

    One write transaction creates the task, links it to the requirement (the trusted
    membership), writes the run's ``chat_origin`` (when the run's ``origin`` names a
    ``session_id`` and ``home``) and records a ``card_created`` run event. Idempotent:
    a requirement that already has a card returns it. Never adopts an existing task, so
    no ``idempotency_key`` is accepted (a worker could pre-create a task under one).
    Composes into a caller's write transaction (a savepoint), so the run step can create a
    repair card in the transaction that records the failed integration (hermes-agent-dkt.21).
    """
    from hermes_cli import kanban_chat_threads as chat_threads
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_epic_runs as runs

    if "idempotency_key" in task_fields:
        raise ValueError("run cards are never adopted by idempotency key")
    with kb.write_txn(conn, allow_nested=True):
        run = runs.get_run(conn, run_id)
        if run is None or run["status"] not in runs.OPEN_RUN_STATUSES:
            raise ValueError(f"run {run_id} is not open")
        req = conn.execute(
            "SELECT id, task_id FROM epic_run_requirements WHERE run_id = ? AND issue_id = ?",
            (run_id, issue_id),
        ).fetchone()
        if req is None:
            raise ValueError(f"issue {issue_id} is not in run {run_id}'s required set")
        if req["task_id"]:
            return str(req["task_id"])
        mark = chat_threads.last_event_id(conn)
        task_id = kb.create_task(
            conn, title=title, body=body, assignee=assignee,
            created_by=f"epic-run:{run_id}", **task_fields,
        )
        conn.execute(
            "UPDATE epic_run_requirements SET task_id = ?, updated_at = ? WHERE id = ?",
            (task_id, runs._now(), req["id"]),
        )
        origin = runs._loads(run["origin"]) or {}
        if isinstance(origin, dict) and origin.get("session_id") and origin.get("home"):
            # Resolved, as the chat's Threads list compares it (hermes-agent-dkt.26).
            chat_threads.record_chat_origin(
                conn, task_id, session_id=str(origin["session_id"]),
                home=str(Path(str(origin["home"])).expanduser().resolve()),
                after_event_id=mark,
            )
        runs._insert_event(conn, run_id, "card_created", {"issue_id": issue_id, "task_id": task_id})
    return task_id
