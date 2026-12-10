"""Board outages: detected from gateway health, recorded after recovery (hermes-agent-dkt.9, task 1.8).

Spec: beads-epic-runner design, Durability Decision 7 ("Store outages"); requirement "A store
outage stops new work, not progress": a board outage is detected from gateway health and recorded
after recovery, and the run reconciles before acting again.

The dispatcher's board connection is made to fail (as an unreadable board file does), then works
again. The board itself is a real Kanban board under pytest's tmp dir.
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from gateway.kanban_board_health import BoardHealth, is_board_unreadable_error
from gateway.kanban_watchers_dispatcher import _KanbanDispatcher, _resolve_dispatcher_settings
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_epic_runs as runs
from hermes_cli import kanban_run_store_outage as outage


@pytest.fixture
def board(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    for var in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_DB", "HERMES_KANBAN_RUN_ID", "HERMES_KANBAN_BOARD"):
        monkeypatch.delenv(var, raising=False)
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    conn = kbc.connect()
    try:
        yield conn
    finally:
        conn.close()


def _action(conn, run_id, kind, key, *, executor_id):
    with kb.write_txn(conn):
        cur = conn.execute(
            "INSERT INTO epic_run_actions (run_id, action_key, kind, status, expected_head, inputs, reserved_at, "
            "executor_id, started_at, attempts) VALUES (?, ?, ?, 'running', NULL, '{}', 1, ?, 1, 1)",
            (run_id, key, kind, executor_id))
    return int(cur.lastrowid)


def _status(conn, action_id):
    return conn.execute("SELECT status FROM epic_run_actions WHERE id = ?", (action_id,)).fetchone()[0]


def _board_outages(conn, run_id):
    return [json.loads(e["payload"]) for e in runs.list_events(conn, run_id) if e["kind"] == outage.BOARD_OUTAGE_EVENT]


def test_a_board_outage_is_published_in_gateway_health_and_recorded_once_after_recovery(board, monkeypatch):
    conn = board
    run_id = runs.create_run(conn, epic_id="ep-1", repo="/nowhere")
    me = runs.EXECUTOR_INSTANCE_ID
    lost_claim = _action(conn, run_id, "claim", "claim:issue:1:x", executor_id=me)
    lost_read = _action(conn, run_id, "observe", "observe:beads_health:1:initial", executor_id=me)
    live = _action(conn, run_id, "close", "close:issue:1:y", executor_id=me)

    published: list[dict] = []
    health = BoardHealth(publish=published.append, published=None)
    dispatcher = _KanbanDispatcher(kb, _resolve_dispatcher_settings({}, kb), board_health=health)
    dispatcher.inflight_actions = lambda: [live]

    real_connect = kbc.connect
    down = {"on": True}

    def connect(*args, **kwargs):
        if down["on"]:
            raise sqlite3.OperationalError("unable to open database file")
        return real_connect(*args, **kwargs)

    monkeypatch.setattr(kbc, "connect", connect)

    # Two unreadable ticks: one outage, one ID, in gateway health.
    assert dispatcher.tick_once_for_board("default") is None
    first = health.outage("default")
    assert first is not None and first["outage_id"].startswith("board-outage-")
    assert dispatcher.tick_once_for_board("default") is None
    assert health.outage("default")["outage_id"] == first["outage_id"]
    assert published[-1]["default"]["status"] == "unavailable"
    assert published[-1]["default"]["outage_id"] == first["outage_id"]
    assert "detail" not in published[-1]["default"]  # no error text in gateway health
    assert _board_outages(conn, run_id) == []  # nothing can be written while the board is down

    # The board reads again: the outage is recorded on the run and reconciled before the run step.
    down["on"] = False
    dispatcher.tick_once_for_board("default")
    [recorded] = _board_outages(conn, run_id)
    assert recorded["outage_id"] == first["outage_id"] and recorded["store"] == "board"
    assert recorded["started_at"] == first["started_at"] and recorded["recovered_at"]
    assert _status(conn, lost_claim) == "unknown"  # its effect may have happened: observed, never rerun
    assert _status(conn, lost_read) in ("reserved", "running")  # a read simply runs again
    assert _status(conn, live) == "running"  # the executor still owns it
    assert health.outage("default") is None and published[-1]["default"] == {"status": "ok"}

    # Recorded once per outage, however many ticks follow.
    dispatcher.tick_once_for_board("default")
    assert len(_board_outages(conn, run_id)) == 1
    # The held claim gets a settle observation, so the run reconciles it before acting on it.
    assert any(a["action_key"].startswith(f"{runs.SETTLE_OBSERVE_PREFIX}{lost_claim}:")
               for a in runs.list_actions(conn, run_id))


def test_a_restarted_gateway_picks_the_open_outage_up_from_gateway_health(board):
    conn = board
    run_id = runs.create_run(conn, epic_id="ep-2", repo="/nowhere")
    published = {"default": {"status": "unavailable", "outage_id": "board-outage-abc123", "since": 1700000000}}
    health = BoardHealth(publish=lambda _b: None, published=lambda: published)
    assert health.outage("default")["outage_id"] == "board-outage-abc123"
    assert health.readable("default", conn) == "board-outage-abc123"
    [recorded] = _board_outages(conn, run_id)
    assert recorded["outage_id"] == "board-outage-abc123" and recorded["started_at"] == 1700000000


def test_only_unreadable_boards_count_as_outages():
    assert is_board_unreadable_error(sqlite3.OperationalError("unable to open database file"))
    assert is_board_unreadable_error(sqlite3.DatabaseError("file is not a database"))
    assert not is_board_unreadable_error(sqlite3.OperationalError("database is locked"))
    assert not is_board_unreadable_error(ValueError("not a board problem"))


def test_gateway_health_carries_board_status_without_paths_or_errors():
    from gateway.status import _coerce_kanban_boards
    assert _coerce_kanban_boards({
        "default": {"status": "unavailable", "outage_id": "board-outage-1", "since": 5, "detail": "/secret/path"},
        "other": {"status": "ok"}, "bad": "x",
    }) == {"default": {"status": "unavailable", "outage_id": "board-outage-1", "since": 5},
           "other": {"status": "ok"}}
