"""Per-call ledger for the metered Gemini API route (route B) in the session database.

One row per Gemini API call: time, session, kind (chat / thread / auxiliary), model, token
counts and Hermes' estimated cost. The month's spend is read back from these rows before
every call, so a deleted chat still counts against the budget (no foreign key on purpose).

The table is created on first use, like the Telegram topic tables: the main schema version
does not move for a route most profiles never turn on. Small route state (the key test
verdict, the 80% notice month, the API's model list) sits in ``state_meta`` under
``gemini_route.*`` keys. Nothing here ever sees or stores the key.
"""

from __future__ import annotations

import json
import time
from datetime import datetime
from typing import Any, Optional

_TABLE_DDL = """CREATE TABLE IF NOT EXISTS gemini_api_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    month TEXT NOT NULL,
    day TEXT NOT NULL,
    session_id TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    input_tokens INTEGER NOT NULL DEFAULT 0,
    cached_tokens INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    thinking_tokens INTEGER NOT NULL DEFAULT 0,
    estimated_cost_usd REAL NOT NULL DEFAULT 0,
    cost_source TEXT NOT NULL DEFAULT ''
)"""
_INDEX_DDL = "CREATE INDEX IF NOT EXISTS idx_gemini_api_calls_month ON gemini_api_calls(month)"
_STATE_PREFIX = "gemini_route."


def _db():
    from hermes_state_registry import acquire
    return acquire()


def _release(db) -> None:
    from hermes_state_registry import release_or_close
    release_or_close(db)


def _ensure(conn) -> None:
    conn.execute(_TABLE_DDL)
    conn.execute(_INDEX_DDL)


def month_key(when: Optional[datetime] = None) -> str:
    """The calendar month in the profile's time zone (``hermes_time``), ``YYYY-MM``."""
    from hermes_time import now
    return (when or now()).strftime("%Y-%m")


def _day_key(when: Optional[datetime] = None) -> str:
    from hermes_time import now
    return (when or now()).strftime("%Y-%m-%d")


def record_call(*, session_id: str, kind: str, model: str, input_tokens: int, cached_tokens: int,
                output_tokens: int, thinking_tokens: int, estimated_cost_usd: float, cost_source: str) -> None:
    """Append one call row. Raises on a database failure; the caller logs it and keeps the turn."""
    from hermes_time import now
    stamp = now()
    row = (time.time(), month_key(stamp), _day_key(stamp), session_id or "", kind or "", model or "",
           int(input_tokens), int(cached_tokens), int(output_tokens), int(thinking_tokens),
           float(estimated_cost_usd), cost_source or "")
    db = _db()
    try:
        def _do(conn):
            _ensure(conn)
            conn.execute(
                "INSERT INTO gemini_api_calls (ts, month, day, session_id, kind, model, input_tokens, cached_tokens,"
                " output_tokens, thinking_tokens, estimated_cost_usd, cost_source) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                row)
        db._execute_write(_do)
    finally:
        _release(db)


def _rows(sql: str, params: tuple) -> list:
    db = _db()
    try:
        try:
            return [dict(r) for r in db._read_all(sql, params)]
        except Exception as exc:  # the table does not exist until the first call
            if "no such table" in str(exc):
                return []
            raise
    finally:
        _release(db)


_TOTALS = ("COUNT(*) AS calls, COALESCE(SUM(input_tokens), 0) AS input_tokens, "
           "COALESCE(SUM(cached_tokens), 0) AS cached_tokens, COALESCE(SUM(output_tokens), 0) AS output_tokens, "
           "COALESCE(SUM(thinking_tokens), 0) AS thinking_tokens, COALESCE(SUM(estimated_cost_usd), 0) AS spent_usd")


def month_totals(month: Optional[str] = None) -> dict[str, Any]:
    """``{calls, input_tokens, cached_tokens, output_tokens, thinking_tokens, spent_usd}`` for the month."""
    rows = _rows(f"SELECT {_TOTALS} FROM gemini_api_calls WHERE month = ?", (month or month_key(),))
    totals = rows[0] if rows else {}
    out = {k: int(totals.get(k) or 0) for k in ("calls", "input_tokens", "cached_tokens", "output_tokens", "thinking_tokens")}
    out["spent_usd"] = float(totals.get("spent_usd") or 0.0)
    return out


def month_usage(month: Optional[str] = None) -> dict[str, Any]:
    """This month's totals, and the same totals by day and by session."""
    month = month or month_key()
    by_day = _rows(f"SELECT day, {_TOTALS} FROM gemini_api_calls WHERE month = ? GROUP BY day ORDER BY day", (month,))
    by_session = _rows(f"SELECT session_id, {_TOTALS} FROM gemini_api_calls WHERE month = ? "
                       "GROUP BY session_id ORDER BY spent_usd DESC", (month,))
    return {"month": month, "totals": month_totals(month), "by_day": by_day, "by_session": by_session}


def get_state(name: str) -> Optional[str]:
    rows = _rows("SELECT value FROM state_meta WHERE key = ?", (_STATE_PREFIX + name,))
    return str(rows[0]["value"]) if rows and rows[0].get("value") is not None else None


def set_state(name: str, value: Optional[str]) -> None:
    db = _db()
    try:
        def _do(conn):
            if value is None:
                conn.execute("DELETE FROM state_meta WHERE key = ?", (_STATE_PREFIX + name,))
            else:
                conn.execute("INSERT INTO state_meta (key, value) VALUES (?, ?) "
                             "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (_STATE_PREFIX + name, value))
        db._execute_write(_do)
    finally:
        _release(db)


def get_json_state(name: str) -> Any:
    raw = get_state(name)
    try:
        return json.loads(raw) if raw else None
    except ValueError:
        return None


def set_json_state(name: str, value: Any) -> None:
    set_state(name, None if value is None else json.dumps(value, sort_keys=True))
