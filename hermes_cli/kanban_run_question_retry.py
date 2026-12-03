"""An answer lets a held run step try again (hermes-agent-dkt.58).

Some run questions say a step is stuck: it could not run after its rounds (``verify_blocked:``,
``integrate_blocked:``, ``delivery_blocked:``), or it ran and failed (``final_check_failed:``, and
``verify_elsewhere_failed:`` unless the answer drops the issue). The run cannot fix the cause; once
the owner has, the one thing it can do is try again. So any answer is a retry:

* :func:`grant_retry` is the answer consumer. It records one ``question_retry`` run event naming the
  question's base key and the newest action of the run at that moment, and tells the chat.
* The phase that asked judges only the rounds after that action (:func:`retries`, :func:`since`):
  a fresh budget of rounds, or a fresh check whose verdict counts. Round numbers in action keys
  keep counting, so no key is reused.
* Asked again, the question gets the next key, ``<base>:retry<n>`` (:func:`ask_key`): the old one is
  consumed, so a second answer needs a new question.
"""

from __future__ import annotations

import re
import sqlite3
from typing import Sequence

from hermes_cli import kanban_epic_runs as runs

RETRY_EVENT = "question_retry"
_RETRY_SUFFIX = re.compile(r":retry\d+$")


def base_key(key: str) -> str:
    """The question's key without its ``:retry<n>`` suffix."""
    return _RETRY_SUFFIX.sub("", str(key))


def ask_key(base: str, retried: int) -> str:
    """The key to ask under after ``retried`` granted retries of ``base``."""
    return base if not retried else f"{base}:retry{int(retried)}"


def retries(conn: sqlite3.Connection, run_id: str, base: str) -> tuple[int, int]:
    """``(retries granted for base, the newest action ID when the last one was granted)``; ``(0, 0)``
    when none was. Read-only."""
    count, after = 0, 0
    for row in conn.execute("SELECT payload FROM epic_run_events WHERE run_id = ? AND kind = ? ORDER BY id",
                            (run_id, RETRY_EVENT)):
        payload = runs._loads(row["payload"])
        if isinstance(payload, dict) and payload.get("base") == base:
            count += 1
            after = max(after, int(payload.get("after_action") or 0))
    return count, after


def since(rounds: Sequence[sqlite3.Row], after: int) -> list[sqlite3.Row]:
    """The rounds reserved after action ``after``."""
    return [r for r in rounds if int(r["id"]) > int(after)]


def grant_retry(ctx: runs.RunStepContext, question: sqlite3.Row) -> None:
    """Answer consumer: the asking phase tries again on its next pass."""
    base = base_key(str(question["question_key"]))
    newest = ctx.conn.execute("SELECT COALESCE(MAX(id), 0) FROM epic_run_actions WHERE run_id = ?",
                              (ctx.run_id,)).fetchone()[0]
    ctx.event(RETRY_EVENT, {"base": base, "question_id": int(question["id"]), "after_action": int(newest)})
    runs.record_message(ctx.conn, ctx.run_id, f"question_retry:{question['id']}", (
        f"Run {ctx.run_id}: trying again after your answer to question #{question['id']}."), kind="notice")


__all__ = ["RETRY_EVENT", "ask_key", "base_key", "grant_retry", "retries", "since"]
