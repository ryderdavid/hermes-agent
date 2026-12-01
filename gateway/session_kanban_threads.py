"""``kanban.threads`` / ``kanban.thread.transcript``: the Kanban cards a chat launched, read-only, for that
chat's viewers (the Android Threads list and its detail view).

A card belongs to a chat only through its ``chat_origin`` event (``hermes_cli/kanban_chat_threads.py``):
written in the creating transaction from the creating agent's own stored session id and profile home. The
read accepts no task, run or board reference it cannot verify against that link, so a forged or foreign
reference answers exactly like an unknown one. Nothing here steers, stops, writes or attaches: Kanban
cards keep their own controls on the board.

The chat is its stored session plus every segment it continues by compression; the profile is this
owner's home. Boards are shared across profiles, so a link records the home that stored its session and
only that home's chats see it. A run's transcript is served only when this owner's own store admitted the
run (``owner_admitted``), never by opening another profile's store.
"""
import asyncio
import base64
import binascii
import json
import sqlite3
from contextlib import closing
from functools import partial
from pathlib import Path

from gateway.session_busy_controls import authorize
from hermes_state_runtime import RuntimeStoreError

DEFAULT_LIMIT = 50
MAX_LIMIT = 100
DEFAULT_ROWS = 50
MAX_ROWS = 200
# Worker messages read back from the run's newest segment before keeping the assistant's prose.
_SCAN_MESSAGES = 400
_CURSOR_MAX_CHARS = 512
LIST_FIELDS = frozenset({'session_id', 'profile', 'cursor', 'limit'})
TRANSCRIPT_FIELDS = frozenset({'session_id', 'profile', 'board', 'task_id', 'run_id', 'limit'})


def handlers(connection):
    return {'kanban.threads': partial(list_threads, connection),
            'kanban.thread.transcript': partial(thread_transcript, connection)}


def _bounded_int(value, default, ceiling):
    if value is None:
        return default
    if type(value) is not int or not 1 <= value <= ceiling:
        raise RuntimeStoreError('invalid_params')
    return value


def _admit(connection, ref, params, fields):
    if set(params) - fields or not isinstance(ref.session_id, str) or not ref.session_id:
        raise RuntimeStoreError('invalid_params')
    authority = connection.authority
    # Cold adoption belongs to session.resume, never a Threads poll.
    if ref.session_id not in authority.sessions:
        raise RuntimeStoreError('not_found')
    authorize(connection, ref, params, 'session:read')
    return authority


def _conversation(authority, ref):
    """``(stored session ids, profile home)`` of the chat ``ref`` names."""
    from gateway.session_ancillary import _compression_lineage, physical_target
    try:
        target = physical_target(authority, ref)
    except KeyError:
        raise RuntimeStoreError('not_found') from None
    tip = authority.db.get_compression_tip(target) or target
    return _compression_lineage(authority.db, tip) | {target}, str(Path(authority.profile_id).resolve())


def _board_paths():
    """``(slug, kanban.db path)`` of every board that exists; never creates one."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_db_boards import list_boards
    seen, boards = set(), []
    for meta in list_boards(include_archived=False):
        slug = meta.get('slug') if isinstance(meta, dict) else None
        if not isinstance(slug, str) or not slug:
            continue
        path = kb.kanban_db_path(board=slug)
        try:
            resolved = path.resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if resolved not in seen:  # a pinned HERMES_KANBAN_DB answers every slug with one file
            seen.add(resolved)
            boards.append((slug, resolved))
    return boards


def _read_only(path):
    conn = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=5)
    conn.row_factory = sqlite3.Row
    return closing(conn)


def _redact(text):
    from agent.redact import redact_sensitive_text
    return redact_sensitive_text(text, force=True)


def _encode_cursor(key):
    return base64.urlsafe_b64encode(json.dumps(key, separators=(',', ':')).encode()).decode()


def _decode_cursor(raw):
    if raw is None:
        return None
    try:
        if not isinstance(raw, str) or len(raw) > _CURSOR_MAX_CHARS:
            raise ValueError
        key = json.loads(base64.urlsafe_b64decode(raw.encode()))
        if (not isinstance(key, list) or len(key) != 3 or type(key[0]) is not int
                or not all(isinstance(part, str) for part in key[1:])):
            raise ValueError
        return tuple(key)
    except (ValueError, binascii.Error, UnicodeDecodeError):
        raise RuntimeStoreError('invalid_params') from None


async def list_threads(connection, ref, params):
    authority = _admit(connection, ref, params, LIST_FIELDS)
    limit = _bounded_int(params.get('limit'), DEFAULT_LIMIT, MAX_LIMIT)
    after = _decode_cursor(params.get('cursor'))
    return await asyncio.to_thread(_list, authority, ref, limit, after)


def _list(authority, ref, limit, after):
    from gateway.session_authorities import owner_scope
    from hermes_cli import kanban_chat_threads as chat_threads
    with owner_scope(authority):
        sessions, home = _conversation(authority, ref)
        boards = _board_paths()
        linked = []
        for board, path in boards:
            try:
                with _read_only(path) as conn:
                    linked.extend((-linked_at, board, task_id)
                                  for task_id, linked_at in chat_threads.linked_tasks(conn, sessions, home))
            except sqlite3.Error:
                continue  # a board being migrated or locked away reads as no links this poll
        # Newest link first; one row per (board, task), however often the chat polls or reconnects.
        ordered = sorted(set(linked))
        if after is not None:
            ordered = [key for key in ordered if key > (-after[0], after[1], after[2])]
        page, more = ordered[:limit], len(ordered) > limit
        by_board, rows, paths = {}, {}, dict(boards)
        for key in page:
            by_board.setdefault(key[1], []).append(key)
        for board, keys in by_board.items():
            try:
                with _read_only(paths[board]) as conn:
                    for key in keys:
                        rows[key] = chat_threads.project_task(conn, key[2], board, redact=_redact,
                                                              owner_db=str(authority.db.db_path))
            except (sqlite3.Error, KeyError):
                continue
        threads = [rows[key] for key in page if rows.get(key) is not None]
    last = page[-1] if page else None
    return {'session_id': ref.session_id, 'threads': threads,
            'next_cursor': _encode_cursor([-last[0], last[1], last[2]]) if more and last else None}


async def thread_transcript(connection, ref, params):
    authority = _admit(connection, ref, params, TRANSCRIPT_FIELDS)
    from hermes_cli import kanban_db as kb
    board, task_id, run_id = params.get('board'), params.get('task_id'), params.get('run_id')
    if (not isinstance(board, str) or not isinstance(task_id, str) or not task_id
            or (run_id is not None and type(run_id) is not int)):
        raise RuntimeStoreError('invalid_params')
    try:
        board = kb._require_slug(board)
    except ValueError:
        raise RuntimeStoreError('invalid_params') from None
    limit = _bounded_int(params.get('limit'), DEFAULT_ROWS, MAX_ROWS)
    return await asyncio.to_thread(_transcript, authority, ref, board, task_id, run_id, limit)


def _unavailable(ref, board, task_id, run_id):
    return {'session_id': ref.session_id, 'board': board, 'task_id': task_id, 'run_id': run_id,
            'available': False, 'running': False, 'rows': [], 'truncated': False}


def _transcript(authority, ref, board, task_id, run_id, limit):
    from gateway.session_authorities import owner_scope
    from hermes_cli import kanban_chat_threads as chat_threads
    with owner_scope(authority):
        sessions, home = _conversation(authority, ref)
        path = dict(_board_paths()).get(board)
        if path is None:
            return _unavailable(ref, board, task_id, run_id)
        try:
            with _read_only(path) as conn:
                # Unlinked, foreign and unknown cards answer alike: no oracle for another chat's tasks.
                if not chat_threads.is_linked(conn, task_id, sessions, home):
                    return _unavailable(ref, board, task_id, run_id)
                admitted = chat_threads.admitted_runs(conn, task_id)
                chosen = run_id if run_id is not None else max(admitted, default=None)
                payload = admitted.get(chosen) if chosen is not None else None
                run = conn.execute('SELECT status FROM task_runs WHERE id=? AND task_id=?',
                                   (chosen, task_id)).fetchone() if payload else None
        except sqlite3.Error:
            return _unavailable(ref, board, task_id, run_id)
        if payload is None or run is None or not chat_threads.same_store(payload['db'], str(authority.db.db_path)):
            return _unavailable(ref, board, task_id, chosen)
        rows, truncated = _worker_rows(authority.db, payload['session_id'], limit)
    return {'session_id': ref.session_id, 'board': board, 'task_id': task_id, 'run_id': chosen,
            'available': True, 'running': run['status'] == 'running', 'rows': rows, 'truncated': truncated}


def _text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return '\n'.join(part.get('text', '') for part in content
                         if isinstance(part, dict) and part.get('type') in ('text', 'output_text'))
    return ''


def _worker_rows(db, worker_session_id, limit):
    """The worker's own prose, newest ``limit`` replies of its newest segment, oldest first. The prompt the
    dispatcher wrote and tool traffic stay out: a read-only view of what the worker said."""
    from hermes_cli.kanban_chat_threads import MESSAGE_CHARS, _bounded
    tip = db.get_compression_tip(worker_session_id) or worker_session_id
    messages = db.get_messages(tip, latest=True, limit=_SCAN_MESSAGES)
    replies = []
    for message in messages:
        if message.get('role') != 'assistant':
            continue
        text = _bounded(_text(message.get('content')), MESSAGE_CHARS, _redact)
        if text:
            replies.append({'role': 'assistant', 'text': text, 'timestamp': message.get('timestamp')})
    truncated = len(replies) > limit or len(messages) >= _SCAN_MESSAGES or tip != worker_session_id
    return replies[-limit:], truncated
