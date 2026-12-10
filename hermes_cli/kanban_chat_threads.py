"""Chat-launched Kanban tasks: the durable chat -> task link and its read-only projection.

A chat sees a Kanban task in its Threads list only when that chat's own agent created it with
``kanban_create``. The link is a ``chat_origin`` task event written inside the creating write
transaction, and only for a task whose ``created`` event that same transaction wrote, so an
idempotent re-create, a retry or a reopened chat never adds a second link and never claims another
chat's task. Its ``session_id`` is the calling agent's stored session id as the tool dispatcher
injects it, never a tool argument, and ``home`` the profile home that stored it.

Nothing else links: not ``tasks.session_id`` (a caller-supplied override, inherited by worker-created
children), titles, projects, task text or task ids a model names. Tasks created before this event
existed have no authoritative origin and stay unlinked.
"""
from __future__ import annotations

import json
import sqlite3
from typing import Any, Iterable, Optional

CHAT_ORIGIN = 'chat_origin'

# Raw board statuses -> the four a chat's Threads list shows. ``archived`` is not shown.
_THREAD_STATUS = {
    'running': 'running', 'blocked': 'blocked', 'review': 'review', 'done': 'done',
    'triage': 'queued', 'todo': 'queued', 'scheduled': 'queued', 'ready': 'queued',
}
MAX_RUNS = 10
TITLE_CHARS = 200
UPDATE_CHARS = 500
SUMMARY_CHARS = 500
MESSAGE_CHARS = 4000


def last_event_id(conn: sqlite3.Connection) -> int:
    """The newest ``task_events`` id: taken inside the creating transaction before ``create_task``."""
    row = conn.execute('SELECT COALESCE(MAX(id), 0) FROM task_events').fetchone()
    return int(row[0] or 0)


def record_chat_origin(conn: sqlite3.Connection, task_id: str, *, session_id: str, home: str,
                       after_event_id: int) -> bool:
    """Link ``task_id`` to the chat that created it, in the caller's write transaction.

    Only a task whose ``created`` event was written after ``after_event_id`` (that is, by this
    transaction) is linked, and at most once: ``create_task`` returning an existing task for an
    ``idempotency_key`` writes no ``created`` event, so a retry links nothing new.
    """
    if not (task_id and session_id and home):
        return False
    created = conn.execute("SELECT 1 FROM task_events WHERE task_id=? AND kind='created' AND id>?",
                           (task_id, int(after_event_id))).fetchone()
    if created is None:
        return False
    if conn.execute('SELECT 1 FROM task_events WHERE task_id=? AND kind=?', (task_id, CHAT_ORIGIN)).fetchone():
        return False
    from hermes_cli.kanban_db import _append_event
    _append_event(conn, task_id, CHAT_ORIGIN, {'session_id': session_id, 'home': home})
    return True


def linked_tasks(conn: sqlite3.Connection, session_ids: Iterable[str], home: str) -> list[tuple[str, int]]:
    """``(task_id, linked_at)`` of every task whose FIRST ``chat_origin`` names one of ``session_ids``
    in profile ``home``; newest first."""
    ids = sorted({s for s in session_ids if isinstance(s, str) and s})
    if not ids or not home:
        return []
    marks = ','.join('?' * len(ids))
    rows = conn.execute(
        f"""SELECT e.task_id, e.created_at FROM task_events e
            JOIN (SELECT task_id, MIN(id) AS first FROM task_events WHERE kind=? GROUP BY task_id) f
              ON f.first = e.id
            WHERE json_extract(e.payload, '$.home') = ? AND json_extract(e.payload, '$.session_id') IN ({marks})
            ORDER BY e.id DESC""",
        (CHAT_ORIGIN, home, *ids)).fetchall()
    return [(str(r[0]), int(r[1] or 0)) for r in rows]


def is_linked(conn: sqlite3.Connection, task_id: str, session_ids: Iterable[str], home: str) -> bool:
    return any(tid == task_id for tid, _ in linked_tasks(conn, session_ids, home))


def _bounded(text: Any, limit: int, redact) -> Optional[str]:
    if text is None:
        return None
    value = redact(str(text)).strip()
    if not value:
        return None
    return value if len(value) <= limit else value[:limit - 1].rstrip() + '\u2026'


def _payload(raw: Any) -> dict:
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def admitted_runs(conn: sqlite3.Connection, task_id: str) -> dict[int, dict]:
    """``run_id -> owner_admitted payload``: the run's worker session in the owner that admitted it."""
    admitted: dict[int, dict] = {}
    for run_id, raw in conn.execute(
            "SELECT run_id, payload FROM task_events WHERE task_id=? AND kind='owner_admitted' "
            "AND run_id IS NOT NULL ORDER BY id", (task_id,)):
        payload = _payload(raw)
        if isinstance(payload.get('session_id'), str) and isinstance(payload.get('db'), str):
            admitted[int(run_id)] = payload
    return admitted


def _block_reason(conn, task_id: str) -> Optional[str]:
    row = conn.execute("SELECT payload FROM task_events WHERE task_id=? AND kind='blocked' ORDER BY id DESC LIMIT 1",
                       (task_id,)).fetchone()
    reason = _payload(row[0]).get('reason') if row else None
    # ``initial_status`` is how a parked-at-creation task records its block, not a reason a person wrote.
    return reason if isinstance(reason, str) and reason and reason != 'initial_status' else None


def _latest_progress(conn, task_id: str, runs: list) -> tuple[Optional[str], int]:
    """The newest worker note: a heartbeat note, a comment, or a finished run's summary."""
    candidates: list[tuple[int, int, str]] = []
    for created_at, event_id, raw in conn.execute(
            "SELECT created_at, id, payload FROM task_events WHERE task_id=? AND kind='heartbeat' "
            "ORDER BY id DESC LIMIT 20", (task_id,)):
        note = _payload(raw).get('note')
        if isinstance(note, str) and note.strip():
            candidates.append((int(created_at or 0), int(event_id), note))
            break
    row = conn.execute('SELECT created_at, id, body FROM task_comments WHERE task_id=? ORDER BY id DESC LIMIT 1',
                       (task_id,)).fetchone()
    if row and isinstance(row[2], str) and row[2].strip():
        candidates.append((int(row[0] or 0), int(row[1]), row[2]))
    for run in runs:
        if run['ended_at'] and isinstance(run['summary'], str) and run['summary'].strip():
            candidates.append((int(run['ended_at']), 0, run['summary']))
            break
    if not candidates:
        return None, 0
    when, _id, text = max(candidates)
    return text, when


def project_task(conn: sqlite3.Connection, task_id: str, board: str, *, redact,
                 owner_db: Optional[str] = None) -> Optional[dict]:
    """One Threads row for a linked task, or None when it is gone or archived.

    Carries only what the row and its read-only detail show: no body, assignee, workspace, tenant,
    claim or process fields. Text is redacted and bounded. ``owner_db``: the reading chat's
    ``state.db``; a run's transcript is offered only when that store admitted the run.
    """
    task = conn.execute('SELECT id, title, status, created_at, started_at, completed_at, current_run_id, '
                        'block_kind, result FROM tasks WHERE id=?', (task_id,)).fetchone()
    if task is None or task['status'] not in _THREAD_STATUS:
        return None
    runs = conn.execute('SELECT id, status, outcome, started_at, ended_at, summary, error FROM task_runs '
                        'WHERE task_id=? ORDER BY id DESC LIMIT ?', (task_id, MAX_RUNS)).fetchall()
    total_runs = conn.execute('SELECT COUNT(*) FROM task_runs WHERE task_id=?', (task_id,)).fetchone()[0]
    admitted = admitted_runs(conn, task_id)

    def readable(run_id: int) -> bool:
        payload = admitted.get(run_id)
        return bool(payload and owner_db and same_store(payload.get('db'), owner_db))

    status = _THREAD_STATUS[task['status']]
    update, kind, when = None, None, 0
    if status == 'blocked':
        update, kind = _block_reason(conn, task_id), 'block'
    if update is None:
        progress, when = _latest_progress(conn, task_id, runs)
        if progress is not None:
            update, kind = progress, 'progress'
        elif status == 'done' and task['result']:
            update, kind = task['result'], 'result'
    times = [task['created_at'], task['started_at'], task['completed_at'], when,
             *(r['started_at'] for r in runs), *(r['ended_at'] for r in runs)]
    return {
        'task_id': task['id'], 'board': board, 'title': _bounded(task['title'], TITLE_CHARS, redact) or task['id'],
        'status': status, 'board_status': task['status'],
        'block_kind': task['block_kind'] if status == 'blocked' else None,
        'update': _bounded(update, UPDATE_CHARS, redact), 'update_kind': kind if update else None,
        'created_at': int(task['created_at'] or 0),
        'updated_at': max(int(t or 0) for t in times),
        'current_run_id': task['current_run_id'],
        'runs': [{'run_id': int(r['id']), 'status': r['status'], 'outcome': r['outcome'],
                  'started_at': int(r['started_at'] or 0), 'ended_at': r['ended_at'],
                  'summary': _bounded(r['summary'] or r['error'], SUMMARY_CHARS, redact),
                  'transcript': readable(int(r['id']))} for r in runs],
        'runs_total': int(total_runs or 0),
    }


def same_store(left: Any, right: Any) -> bool:
    from pathlib import Path
    try:
        return isinstance(left, str) and isinstance(right, str) and Path(left).resolve() == Path(right).resolve()
    except (OSError, RuntimeError):
        return False
