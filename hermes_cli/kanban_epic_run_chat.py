"""The originating chat controls its epic run (hermes-agent-dkt.26, task 5.1).

Design Decision 14 of ``beads-epic-runner``: the chat is the control surface. Board side only;
``gateway/epic_run_chat.py`` routes the ``/epic`` slash command here and delivers run messages.

* **Which run.** A chat controls the unfinished runs whose ``origin`` (written at kickoff,
  ``kanban_epic_run_start``) names one of its stored session ids in its profile home.
* **status** shows each issue's current phase (``kanban_run_issue_status``, hermes-agent-dkt.54):
  waiting to start and why, running with its route, heartbeat age and last verified checkpoint
  (and whether a silent writer's claim is held until its processes are gone, hermes-agent-dkt.8),
  handed off, verifying, accepted and waiting to integrate, integrating, integrated, parked (budget
  or elapsed-time cap) or blocked waiting on the owner and why (hermes-agent-dkt.68), or done. Attempt numbers are the card's own, from 1. Then the next issue's
  waiting reason, peak overlap and the width limit
  (``kanban_run_admission.parallelism_status``), done and parked issues ("waiting on parked <id>"
  with why, ``kanban_run_incomplete``), issues dropped from scope and the dependants that no longer
  wait on them (hermes-agent-dkt.48), issues the owner added to the required set
  (``kanban_run_scope``, hermes-agent-dkt.45), open questions, Beads health and the last receipt.
* **pause / resume** set the run's status. Admission refuses every claim path while the run is
  paused (``kanban_run_admission.check_claim``); running writers finish their attempt.
* **abandon** (hermes-agent-dkt.70, ``kanban_run_abandon``) is two steps: the first says what
  would be stopped and what would remain, and only ``/epic abandon <run> confirm`` soon after ends
  the run, stops its running cards and releases its staging hold. A run that has ended is refused.
* **Answers.** Each question has a durable ID tied to its run, its card and issue, and the
  run's chat. A bare answer is accepted only when exactly one question is pending; otherwise the
  chat gets the pending questions, numbered by their IDs, and answers one by number. An answer
  is recorded once (a compare-and-swap on the pending question, plus the reply's own key when
  the chat has one), so a redelivered reply applies nothing. The run step then consumes it once
  (:func:`install`): a card held by a block-recurrence question gets the answer as a comment and
  is unblocked, which resumes only its issue. Every question kind the run raises has an answer
  consumer (:func:`register_answer_consumer`) or is marked non-blocking
  (:func:`register_non_blocking`): a phase reads its answer, and consuming it is all it takes to
  stop it blocking (hermes-agent-dkt.58). ``tests/hermes_cli/test_kanban_run_question_registry.py``
  fails for a kind raised in the code without either. A kind can also let the owner ask for an
  answered question to be asked again (:func:`register_reask`): ``/epic answer <n> recheck`` on a
  named observation the owner did not confirm asks it again for the same revision (hermes-agent-dkt.60).
* **Messages.** Every run message is a row in ``epic_run_messages`` with a stable
  ``message_id``, recorded before delivery is tried (questions record theirs in the same
  transaction). Delivery notes each attempt and marks the message delivered only after the chat
  took it; a restart in between redelivers the same ID, which the chat replaces in place.
* **Messaging chats** (hermes-agent-dkt.42). A Telegram or other messaging chat cannot remove
  duplicates by ID, so a send to one is first claimed in ``epic_run_message_sends``
  (:func:`claim_send`). A send that failed releases its claim and is tried again; a claim that
  is still there after a restart may have reached the chat, so its message is acknowledged
  without being sent again.
"""

from __future__ import annotations

import logging
import re
import sqlite3
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

from hermes_cli import kanban_epic_runs as runs

_log = logging.getLogger(__name__)

PENDING = "pending"
ANSWERED = "answered"
CONSUMED = "consumed"

MESSAGE_PENDING = "pending"
MESSAGE_DELIVERED = "delivered"

SEND_SENDING = "sending"
SEND_SENT = "sent"
SEND_UNCONFIRMED = "unconfirmed"
CLAIMED, SETTLE, SETTLED = "claimed", "settle", "settled"

COMMAND = "epic"
VERBS = ("status", "pause", "resume", "answer", "abandon")
CHAT_AUTHOR = "chat"

HELP = (
    "Start an epic run, or control the one this chat started:\n"
    "  /epic start <epic> [repo] propose a run; it starts only when you confirm the proposal\n"
    "  /epic status            writers, what the next issue waits on, questions, Beads health\n"
    "  /epic pause             stop admitting new work (running work finishes its attempt)\n"
    "  /epic resume            admit work again\n"
    "  /epic answer <text>     answer the one pending question\n"
    "  /epic answer <n> <text> answer question #n\n"
    "  /epic answer <n> recheck ask an observation you did not confirm again, on the same revision\n"
    "  /epic abandon           say what abandoning would stop and leave; it needs a confirm\n"
    "  /epic abandon <run> confirm  end the run for good (within 10 minutes of the request)\n"
    "Name a run (er_...) after the verb when this chat has more than one."
)

_RUN_ID = re.compile(r"^er_[0-9a-f]+$")
_QUESTION_NO = re.compile(r"^#?(\d+)$")

# A consumer returns DEFER to leave the answer unconsumed: the next run step offers it again
# (hermes-agent-dkt.73: a drop waits for an integration of its issue that is already running).
DEFER = "defer"
AnswerConsumer = Callable[[runs.RunStepContext, sqlite3.Row], Optional[str]]
_CONSUMERS: dict[str, AnswerConsumer] = {}
# Question kinds whose already-answered question the owner may ask to have asked again
# (``/epic answer <n> recheck``, hermes-agent-dkt.60): ``(conn, run_id, question, text)`` returns
# the reply when the text is such a request, else None. Runs inside the answer's write transaction.
Reasker = Callable[[sqlite3.Connection, str, sqlite3.Row, str], Optional[str]]
_REASKERS: dict[str, Reasker] = {}
# Question kinds (key prefixes) whose answer a phase reads itself, each with what reads it.
_NON_BLOCKING: dict[str, str] = {}


def _now() -> int:
    return int(time.time())


def _same_home(left: Any, right: Any) -> bool:
    try:
        return (isinstance(left, str) and isinstance(right, str) and bool(left) and bool(right)
                and Path(left).expanduser().resolve() == Path(right).expanduser().resolve())
    except (OSError, RuntimeError):
        return False


def _origin(run: sqlite3.Row) -> dict:
    origin = runs._loads(run["origin"])
    return origin if isinstance(origin, dict) else {}


# --------------------------------------------------------------------------
# Which runs a chat controls
# --------------------------------------------------------------------------

def chat_runs(conn: sqlite3.Connection, session_ids: Iterable[str], home: str) -> list[sqlite3.Row]:
    """The unfinished runs whose origin names one of ``session_ids`` in profile ``home``, oldest first."""
    ids = {s for s in session_ids if isinstance(s, str) and s}
    if not ids or not home:
        return []
    try:
        rows = conn.execute(
            "SELECT * FROM epic_runs WHERE ended_at IS NULL AND origin IS NOT NULL ORDER BY created_at, id"
        ).fetchall()
    except sqlite3.OperationalError:
        return []  # a board opened before the run tables existed
    return [r for r in rows
            if _origin(r).get("session_id") in ids and _same_home(_origin(r).get("home"), home)]


# --------------------------------------------------------------------------
# status
# --------------------------------------------------------------------------

def pending_questions(conn: sqlite3.Connection, run_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM epic_run_questions WHERE run_id = ? AND status = ? ORDER BY id", (run_id, PENDING),
    ).fetchall()


def _heartbeat_age(conn: sqlite3.Connection, task_id: str, now: int) -> Optional[int]:
    row = conn.execute(
        "SELECT r.last_heartbeat_at AS hb, r.started_at AS started FROM tasks t "
        "JOIN task_runs r ON r.id = t.current_run_id WHERE t.id = ?", (task_id,),
    ).fetchone()
    if row is None:
        return None
    seen = row["hb"] or row["started"]
    return max(0, now - int(seen)) if seen else None


# Verified checkpoints of a run card: an attempt's checkout verified at its expected base, and a
# handoff whose candidate commit passed verification.
_CHECKPOINT_EVENTS = {"run_checkout": ("base", "base"), "run_handoff_accepted": ("handoff", "candidate_commit")}


def _last_checkpoint(conn: sqlite3.Connection, task_id: str, now: int) -> Optional[dict[str, Any]]:
    """The card's newest verified checkpoint: what it is, its commit, its attempt and its age."""
    kinds = tuple(_CHECKPOINT_EVENTS)
    row = conn.execute(
        f"SELECT kind, payload, run_id, created_at FROM task_events WHERE task_id = ? "
        f"AND kind IN ({','.join('?' * len(kinds))}) ORDER BY id DESC LIMIT 1", (task_id, *kinds),
    ).fetchone()
    if row is None:
        return None
    what, field = _CHECKPOINT_EVENTS[row["kind"]]
    payload = runs._loads(row["payload"])
    sha = payload.get(field) if isinstance(payload, dict) else None
    from hermes_cli.kanban_run_cards import card_attempt
    return {"kind": what, "sha": sha, "attempt": row["run_id"],
            "card_attempt": card_attempt(conn, task_id, row["run_id"]),
            "age": max(0, now - int(row["created_at"])) if row["created_at"] else None}


def _held(conn: sqlite3.Connection, task_id: str, attempt: Optional[int]) -> Optional[list]:
    """When the attempt's release was deferred because its worker, or a process it started, is
    still alive: the PIDs the newest deferral named ([] when it named the worker only)."""
    if attempt is None:
        return None
    row = conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND run_id = ? AND kind = 'reclaim_deferred' "
        "ORDER BY id DESC LIMIT 1", (task_id, int(attempt)),
    ).fetchone()
    if row is None:
        return None
    payload = runs._loads(row["payload"])
    payload = payload if isinstance(payload, dict) else {}
    return list(payload.get("processes_alive") or [])


def chat_status(conn: sqlite3.Connection, run_id: str, *, now: Optional[int] = None) -> dict[str, Any]:
    """Everything ``/epic status`` shows, as data. Read-only."""
    from hermes_cli.kanban_epic_run_beads_health import beads_health_status
    from hermes_cli.kanban_run_admission import parallelism_status
    from hermes_cli.kanban_run_delivery import DROPPED
    from hermes_cli.kanban_run_incomplete import blocked_issues, parked_issues
    from hermes_cli.kanban_run_issue_status import issue_phases
    from hermes_cli.kanban_run_scope import added_issues

    now = _now() if now is None else now
    run = runs.get_run(conn, run_id)
    if run is None:
        raise ValueError(f"no such run {run_id}")
    parallel = parallelism_status(conn, run_id)
    for writer in parallel["writers"]:
        writer["heartbeat_age"] = _heartbeat_age(conn, writer["task_id"], now)
        writer["last_checkpoint"] = _last_checkpoint(conn, writer["task_id"], now)
        writer["held"] = _held(conn, writer["task_id"], writer["attempt"])
    issues = conn.execute(
        "SELECT r.issue_id AS issue_id, r.task_id AS task_id, t.status AS status, r.status AS requirement "
        "FROM epic_run_requirements r LEFT JOIN tasks t ON t.id = r.task_id WHERE r.run_id = ? ORDER BY r.id",
        (run_id,),
    ).fetchall()
    receipt = conn.execute(
        "SELECT body, created_at FROM epic_run_messages WHERE run_id = ? AND kind = 'receipt' "
        "ORDER BY id DESC LIMIT 1", (run_id,),
    ).fetchone()
    parked, blocked = parked_issues(conn, run_id), blocked_issues(conn, run_id)
    return {
        "run_id": run_id, "epic_id": run["epic_id"], "run_status": run["status"],
        "writers": parallel["writers"], "issues": issue_phases(conn, run_id),
        "next_waiting": parallel["next_waiting"],
        "peak_overlap": parallel["peak_overlap"], "width_limit": parallel["width_limit"],
        "done": [i["issue_id"] for i in issues
                 if i["status"] in ("done", "archived") and i["requirement"] != DROPPED],
        "dropped": _dropped(conn, run, issues),
        "added": added_issues(conn, run_id),
        "parked": [p["issue_id"] for p in parked],
        "blocked": [{"issue_id": b["issue_id"], "task_id": b["task_id"], "why": b["why"]} for b in blocked],
        "waiting_on_parked": parked,
        "questions": [{"id": int(q["id"]), "issue_id": q["issue_id"], "body": q["body"]}
                      for q in pending_questions(conn, run_id)],
        "beads": beads_health_status(conn, run_id),
        "last_receipt": receipt["body"] if receipt is not None else None,
    }


def _dropped(conn: sqlite3.Connection, run: sqlite3.Row, issues: list) -> list[dict[str, Any]]:
    """Each issue dropped from the run's scope, with the dependants that no longer wait on it."""
    from hermes_cli.kanban_run_delivery import DROPPED
    from hermes_cli.kanban_run_release import dropped_prerequisites
    out = []
    for issue in (i["issue_id"] for i in issues if i["requirement"] == DROPPED):
        out.append({"issue_id": issue, "dependants": [
            i["issue_id"] for i in issues if i["requirement"] != DROPPED
            and issue in dropped_prerequisites(conn, run, i["issue_id"])]})
    return out


def _age(seconds: Optional[int]) -> str:
    if seconds is None:
        return "no heartbeat yet"
    if seconds < 120:
        return f"heartbeat {seconds}s ago"
    return f"heartbeat {seconds // 60}m ago"


def _checkpoint(checkpoint: Optional[dict[str, Any]]) -> str:
    if not checkpoint:
        return "no verified checkpoint yet"
    sha = (checkpoint["sha"] or "?")[:12]
    age = checkpoint["age"]
    when = "" if age is None else (f" {age}s ago" if age < 120 else f" {age // 60}m ago")
    number = checkpoint.get("card_attempt") or checkpoint["attempt"]
    return f"last checkpoint {checkpoint['kind']} {sha} (attempt {number}){when}"


def _writer_detail(w: dict[str, Any]) -> str:
    line = f"{_age(w['heartbeat_age'])}; {_checkpoint(w.get('last_checkpoint'))}"
    held = w.get("held")
    if held is not None:
        line += ("; held until its worker and processes " + (f"{', '.join(map(str, held))} " if held else "")
                 + "are gone")
    return line


def _issue_line(issue: dict[str, Any], writers: dict[str, dict[str, Any]]) -> str:
    """``  <issue> (card <task>, attempt <n>): <phase>[ <detail>]``; a running issue adds its
    writer's heartbeat, last checkpoint and any hold."""
    from hermes_cli.kanban_run_issue_status import RUNNING
    card = []
    if issue["task_id"]:
        card.append(f"card {issue['task_id']}")
    if issue["attempt"]:
        card.append(f"attempt {issue['attempt']}")
    head = f"  {issue['issue_id']}" + (f" ({', '.join(card)})" if card else "") + f": {issue['phase']}"
    details = [issue["detail"]] if issue["detail"] else []
    writer = writers.get(issue["task_id"]) if issue["phase"] == RUNNING else None
    if writer is not None:
        details.append(_writer_detail(writer))
    if not details:
        return head
    return head + (" " if issue["phase"] == RUNNING and issue["detail"] else ": ") + "; ".join(details)


def format_status(status: dict[str, Any]) -> str:
    lines = [f"Run {status['run_id']} (epic {status['epic_id']}) is {status['run_status']}."]
    if status["run_status"] == "paused":
        lines.append("Paused: no new work is admitted until /epic resume.")
    parked = status.get("waiting_on_parked") or []
    if status["run_status"] == runs.INCOMPLETE:
        lines.append("Incomplete: nothing is published or deployed until the parked issue is resolved.")
    if parked:
        from hermes_cli.kanban_run_incomplete import waiting_on_parked
        text = waiting_on_parked(parked)
        lines.append(text[0].upper() + text[1:] + ".")
    writers = status["writers"]
    width = status["width_limit"]
    lines.append(f"Writers: {len(writers)}" + (f" of {width}" if width else "")
                 + f"; peak overlap {status['peak_overlap']}.")
    by_card = {w["task_id"]: w for w in writers}
    issues = status.get("issues") or []
    if issues:
        lines.append("Issues:")
        lines.extend(_issue_line(i, by_card) for i in issues)
    waiting = status["next_waiting"]
    if waiting:
        lines.append(f"Next: {waiting['issue_id']} waits on {waiting['reason']}: {waiting['detail']}")
    else:
        lines.append("Next: no issue is waiting.")
    lines.append("Done: " + (", ".join(status["done"]) or "none") + ".")
    lines.append("Parked: " + (", ".join(status["parked"]) or "none") + ".")
    blocked = status.get("blocked") or []
    if blocked:
        lines.append("Blocked, waiting on you: " + ", ".join(f"{b['issue_id']} (card {b['task_id']})"
                                                          for b in blocked) + ".")
    for dropped in status.get("dropped") or []:
        released = dropped["dependants"]
        lines.append(f"Dropped from scope: {dropped['issue_id']}"
                     + (f"; {', '.join(released)} no longer wait{'s' if len(released) == 1 else ''} on it."
                        if released else "."))
    for added in status.get("added") or []:
        lines.append(f"Added to scope by your confirmed change: {added['issue_id']} ({added['title']}), "
                     f"from discovery {added['discovery_id']}.")
    questions = status["questions"]
    if questions:
        lines.append(f"Open questions: {len(questions)}")
        lines.extend(_question_line(q) for q in questions)
    else:
        lines.append("Open questions: none.")
    beads = status["beads"]
    lines.append(f"Beads: {beads['state']}. {beads['message']}")
    lines.append("Last receipt: " + (status["last_receipt"] or "none yet."))
    return "\n".join(lines)


def _question_line(question: Any) -> str:
    about = f" (issue {question['issue_id']})" if question["issue_id"] else ""
    return f"  #{question['id']}{about}: {question['body']}"


# --------------------------------------------------------------------------
# pause / resume
# --------------------------------------------------------------------------

def set_status_from_chat(conn: sqlite3.Connection, run_id: str, status: str) -> str:
    """``pause`` (active -> paused) or ``resume`` (paused -> active); returns the reply."""
    from hermes_cli.kanban_db import write_txn
    want, need = {"paused": ("paused", "active"), "active": ("active", "paused")}[status]
    with write_txn(conn):
        run = runs.get_run(conn, run_id)
        if run is not None and run["ended_at"] is None and run["status"] == runs.INCOMPLETE:
            return (f"Run {run_id} is incomplete: it is waiting on a parked issue and admits nothing. "
                    "Unblock or resolve the parked card and it returns to active by itself.")
        if run is None or run["ended_at"] is not None or run["status"] not in runs.OPEN_RUN_STATUSES:
            return f"Run {run_id} has ended; there is nothing to {'pause' if want == 'paused' else 'resume'}."
        if run["status"] == want:
            return f"Run {run_id} is already {want}."
        conn.execute("UPDATE epic_runs SET status = ?, updated_at = ? WHERE id = ? AND status = ?",
                     (want, _now(), run_id, need))
        runs._insert_event(conn, run_id, "run_status", {"status": want, "by": CHAT_AUTHOR})
    if want == "paused":
        return (f"Run {run_id} is paused. No new work is admitted by any path; "
                "cards already running finish their attempt. /epic resume restarts it.")
    from hermes_cli.kanban_run_wake import request_wake
    request_wake("run_resumed")  # admit ready work now, not on the next tick (hermes-agent-dkt.61)
    return f"Run {run_id} is active again; ready work is admitted within seconds."


# --------------------------------------------------------------------------
# Answers
# --------------------------------------------------------------------------

def answer_question(
    conn: sqlite3.Connection, run_id: str, text: str, *,
    question_id: Optional[int] = None, reply_key: Optional[str] = None,
) -> dict[str, Any]:
    """Record an answer once. ``outcome`` is ``applied``, ``choose`` (more than one question is
    pending and none was named; ``questions`` lists them), ``already_answered``, ``no_pending``,
    ``unknown_question``, or ``reask`` (a question named by number was answered already, and its
    kind took the text as a request to ask it again; ``reply`` says what happened). ``reply_key`` identifies the chat's reply when it has one: a reply
    seen before applies nothing, whatever is pending now."""
    from hermes_cli.kanban_db import write_txn
    text = (text or "").strip()
    if not text:
        raise ValueError("an answer needs text")
    with write_txn(conn):
        if reply_key:
            seen = conn.execute(
                "SELECT * FROM epic_run_questions WHERE run_id = ? AND answer_key = ?", (run_id, reply_key),
            ).fetchone()
            if seen is not None:
                return {"outcome": "already_answered", "question": seen}
        if question_id is None:
            pending = pending_questions(conn, run_id)
            if not pending:
                return {"outcome": "no_pending"}
            if len(pending) > 1:
                return {"outcome": "choose", "questions": pending}
            question = pending[0]
        else:
            question = conn.execute(
                "SELECT * FROM epic_run_questions WHERE run_id = ? AND id = ?", (run_id, int(question_id)),
            ).fetchone()
            if question is None:
                return {"outcome": "unknown_question", "question_id": int(question_id)}
        if question_id is not None and question["status"] != PENDING:
            reask = next((fn for prefix, fn in _REASKERS.items()
                          if str(question["question_key"]).startswith(prefix)), None)
            reply = reask(conn, run_id, question, text) if reask is not None else None
            if reply is not None:
                return {"outcome": "reask", "question": question, "reply": reply}
        applied = conn.execute(
            "UPDATE epic_run_questions SET status = ?, answer = ?, answered_at = ?, answer_key = ? "
            "WHERE id = ? AND status = ?",
            (ANSWERED, text, _now(), reply_key, question["id"], PENDING),
        ).rowcount == 1
        if not applied:
            return {"outcome": "already_answered", "question": question}
        runs._insert_event(conn, run_id, "question_answered", {
            "question_id": int(question["id"]), "question_key": question["question_key"],
            "issue_id": question["issue_id"], "by": CHAT_AUTHOR,
        })
    from hermes_cli.kanban_run_wake import request_wake
    request_wake("question_answered")  # its consumer runs on a prompt step (hermes-agent-dkt.61)
    return {"outcome": "applied", "question": question}


def format_answer(run_id: str, result: dict[str, Any]) -> str:
    outcome = result["outcome"]
    if outcome == "applied":
        q = result["question"]
        about = f" (issue {q['issue_id']})" if q["issue_id"] else ""
        return (f"Answer recorded for question #{q['id']}{about}. "
                "It resumes only that issue, on the run's next step.")
    if outcome == "choose":
        questions = result["questions"]
        return "\n".join([
            f"{len(questions)} questions are waiting in run {run_id}, so a bare answer could mean either. "
            "Which one is it for?",
            *(_question_line(q) for q in questions),
            "Reply with /epic answer <number> <your answer>.",
        ])
    if outcome == "reask":
        return result["reply"]
    if outcome == "already_answered":
        return f"Question #{result['question']['id']} was already answered; this reply changed nothing."
    if outcome == "no_pending":
        return f"No question is waiting in run {run_id}."
    return f"Run {run_id} has no question #{result['question_id']}."


def register_answer_consumer(prefix: str, consumer: AnswerConsumer) -> None:
    """Apply an answered question whose key starts with ``prefix``, inside the run step."""
    _CONSUMERS[prefix] = consumer


def register_reask(prefix: str, reask: Reasker) -> None:
    """Let the owner ask for an answered question of kind ``prefix`` to be asked again."""
    _REASKERS[prefix] = reask


def register_non_blocking(prefix: str, why: str) -> None:
    """Mark the question kind ``prefix`` as needing no consumer: ``why`` names the phase that reads
    its answer. Consuming it (as every answered question is) is all it takes to stop it blocking."""
    _NON_BLOCKING[prefix] = why


def answer_handling(key: str) -> Optional[str]:
    """``consumer`` or ``non_blocking`` for a question key whose kind is registered, else None."""
    key = str(key)
    if any(key.startswith(prefix) for prefix in _CONSUMERS):
        return "consumer"
    if any(key.startswith(prefix) for prefix in _NON_BLOCKING):
        return "non_blocking"
    return None


def _resume_blocked_card(ctx: runs.RunStepContext, question: sqlite3.Row) -> None:
    """A block-recurrence question: the answer goes on the card, and only that card is unblocked."""
    from hermes_cli import kanban_db as kb
    task_id = question["task_id"] or str(question["question_key"]).split(":")[1]
    if kb.get_task(ctx.conn, task_id) is None:
        return
    kb.add_comment(ctx.conn, task_id, CHAT_AUTHOR, f"Answer to question #{question['id']}: {question['answer']}")
    kb.unblock_task(ctx.conn, task_id)


def consume_answers(ctx: runs.RunStepContext) -> None:
    """Run phase: consume each answered question of the run exactly once (a consumer that returns
    :data:`DEFER` leaves it answered for a later step)."""
    for question in ctx.conn.execute(
        "SELECT * FROM epic_run_questions WHERE run_id = ? AND status = ? ORDER BY id", (ctx.run_id, ANSWERED),
    ).fetchall():
        key = str(question["question_key"])
        consumer = next((fn for prefix, fn in _CONSUMERS.items() if key.startswith(prefix)), None)
        if consumer is not None:
            if consumer(ctx, question) == DEFER:
                continue  # still answered: it blocks what it blocked, and is offered again next step
        elif answer_handling(key) is None:
            _log.warning("epic run %s: question %s (%s) has no answer consumer; consumed as it is",
                         ctx.run_id, question["id"], key)
        if ctx.conn.execute(
            "UPDATE epic_run_questions SET status = ?, consumed_at = ? WHERE id = ? AND status = ?",
            (CONSUMED, ctx.now, question["id"], ANSWERED),
        ).rowcount == 1:
            ctx.event("question_consumed", {"question_id": int(question["id"]), "question_key": key,
                                            "issue_id": question["issue_id"], "task_id": question["task_id"]})


def install() -> None:
    """Register the answer phase and the built-in consumers (idempotent)."""
    register_answer_consumer("block_loop:", _resume_blocked_card)
    # An incomplete run still takes answers: an answer can resolve the parked issue.
    from hermes_cli.kanban_run_phases import PHASE_ORDER
    runs.register_run_phase("chat_answers", consume_answers, statuses=("active", runs.INCOMPLETE),
                            order=PHASE_ORDER["chat_answers"])


# --------------------------------------------------------------------------
# Messages to the originating chat
# --------------------------------------------------------------------------

def undelivered_messages(conn: sqlite3.Connection, home: str) -> list[dict[str, Any]]:
    """Messages not yet delivered for runs started from a chat in profile ``home``, oldest first."""
    try:
        rows = conn.execute(
            "SELECT m.*, r.origin AS origin FROM epic_run_messages m JOIN epic_runs r ON r.id = m.run_id "
            "WHERE m.status = ? ORDER BY m.id", (MESSAGE_PENDING,),
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    out = []
    for row in rows:
        origin = runs._loads(row["origin"]) or {}
        if isinstance(origin, dict) and origin.get("session_id") and _same_home(origin.get("home"), home):
            out.append({"message_id": row["message_id"], "run_id": row["run_id"], "kind": row["kind"],
                        "body": row["body"], "attempts": int(row["attempts"]),
                        "session_id": str(origin["session_id"])})
    return out


def note_attempt(conn: sqlite3.Connection, message_id: str) -> None:
    """Record a delivery attempt before it is made."""
    from hermes_cli.kanban_db import write_txn
    with write_txn(conn):
        conn.execute("UPDATE epic_run_messages SET attempts = attempts + 1, attempted_at = ? "
                     "WHERE message_id = ? AND status = ?", (_now(), message_id, MESSAGE_PENDING))


def mark_delivered(conn: sqlite3.Connection, message_id: str) -> bool:
    """The chat took the message: never deliver it again."""
    from hermes_cli.kanban_db import write_txn
    now = _now()
    with write_txn(conn):
        row = conn.execute("SELECT question_id FROM epic_run_messages WHERE message_id = ? AND status = ?",
                           (message_id, MESSAGE_PENDING)).fetchone()
        if row is None:
            return False
        conn.execute("UPDATE epic_run_messages SET status = ?, delivered_at = ? WHERE message_id = ?",
                     (MESSAGE_DELIVERED, now, message_id))
        if row["question_id"] is not None:
            conn.execute("UPDATE epic_run_questions SET delivered_at = COALESCE(delivered_at, ?) WHERE id = ?",
                         (now, row["question_id"]))
    return True


def claim_send(conn: sqlite3.Connection, message_id: str, route: dict[str, Any]) -> str:
    """Claim the one platform send of a pending message to a messaging chat, before it is tried.

    ``claimed``: this process holds the claim and sends now. ``settle``: an earlier attempt
    already claimed it and may have reached the chat (a platform cannot remove duplicates), so the
    message is only acknowledged. ``settled``: the message is no longer pending."""
    from hermes_cli.kanban_db import write_txn
    now = _now()
    with write_txn(conn):
        if conn.execute("SELECT 1 FROM epic_run_messages WHERE message_id = ? AND status = ?",
                        (message_id, MESSAGE_PENDING)).fetchone() is None:
            return SETTLED
        inserted = conn.execute(
            "INSERT OR IGNORE INTO epic_run_message_sends (message_id, platform, chat_id, thread_id, state, "
            "claimed_by, claimed_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (message_id, str(route["platform"]), str(route["chat_id"]),
             None if route.get("thread_id") is None else str(route["thread_id"]),
             SEND_SENDING, runs.EXECUTOR_INSTANCE_ID, now),
        ).rowcount == 1
        if inserted:
            conn.execute("UPDATE epic_run_messages SET attempts = attempts + 1, attempted_at = ? "
                         "WHERE message_id = ?", (now, message_id))
            return CLAIMED
        # Found after the process that claimed it stopped: whether it arrived is unknown.
        conn.execute("UPDATE epic_run_message_sends SET state = ? WHERE message_id = ? AND state = ?",
                     (SEND_UNCONFIRMED, message_id, SEND_SENDING))
    return SETTLE


def note_sent(conn: sqlite3.Connection, message_id: str, platform_message_id: Optional[str] = None) -> None:
    """The platform took the claimed send."""
    from hermes_cli.kanban_db import write_txn
    with write_txn(conn):
        conn.execute("UPDATE epic_run_message_sends SET state = ?, sent_at = ?, platform_message_id = ? "
                     "WHERE message_id = ? AND state = ?",
                     (SEND_SENT, _now(), platform_message_id, message_id, SEND_SENDING))


def release_send(conn: sqlite3.Connection, message_id: str) -> None:
    """The platform refused this process's claimed send: nothing reached the chat, so a later
    tick may try again."""
    from hermes_cli.kanban_db import write_txn
    with write_txn(conn):
        conn.execute("DELETE FROM epic_run_message_sends WHERE message_id = ? AND state = ? AND claimed_by = ?",
                     (message_id, SEND_SENDING, runs.EXECUTOR_INSTANCE_ID))


# --------------------------------------------------------------------------
# The /epic command
# --------------------------------------------------------------------------

def _drop_words(text: str, count: int) -> str:
    for _ in range(count):
        text = re.sub(r"^\s*\S+", "", text, count=1)
    return text.strip()


def _ended_chat_run(boards, connect, run_id: str, session_ids, home: str) -> Optional[sqlite3.Row]:
    """Run ``run_id`` when this chat started it and it has ended, else None."""
    ids = set(session_ids)
    for _slug, path in boards:
        try:
            with connect(path) as conn:
                run = runs.get_run(conn, run_id)
        except sqlite3.Error:
            continue
        if (run is not None and run["ended_at"] is not None and _origin(run).get("session_id") in ids
                and _same_home(_origin(run).get("home"), home)):
            return run
    return None


def run_command(
    args: str, *, session_ids: Iterable[str], home: str, boards: Iterable[tuple[str, Path]],
    reply_key: Optional[str] = None, connect: Optional[Callable[[Path], Any]] = None,
) -> str:
    """``/epic <verb> [run] [args]`` for the chat named by ``session_ids`` in ``home``.

    ``boards`` is ``(slug, kanban.db path)`` of every board; ``reply_key`` is the chat's own ID
    for this reply, when it has one (answers only)."""
    from hermes_cli.kanban_db_connect import connect_closing
    connect = connect or (lambda path: connect_closing(db_path=Path(path)))
    raw = args or ""
    words = raw.split()
    verb = words[0].lower() if words else ""
    rest = words[1:]
    consumed = 1
    if verb == "start":
        return "Use /epic start in a chat: it proposes a run for this chat to confirm."
    if verb in ("", "help", "-h", "--help", "?") or verb not in VERBS:
        return HELP if verb in ("", "help", "-h", "--help", "?") else f"Unknown /epic verb {verb!r}.\n{HELP}"
    named = rest[0] if rest and _RUN_ID.match(rest[0]) else None
    if named:
        rest, consumed = rest[1:], consumed + 1
    session_ids = list(session_ids)
    found: list[tuple[Path, sqlite3.Row]] = []
    for _slug, path in boards:
        try:
            with connect(path) as conn:
                found.extend((path, run) for run in chat_runs(conn, session_ids, home))
        except sqlite3.Error:
            continue
    if named:
        found = [(p, r) for p, r in found if r["id"] == named]
        if not found and verb == "abandon":
            ended = _ended_chat_run(boards, connect, named, session_ids, home)
            if ended is not None:
                from hermes_cli.kanban_run_abandon import _ended
                return _ended(ended)
        if not found:
            return f"Run {named} was not started from this chat, or it has ended."
    if not found:
        return "This chat has no unfinished epic run."
    if len(found) > 1:
        return "\n".join(["This chat has more than one unfinished epic run; name one:",
                          *(f"  {r['id']} (epic {r['epic_id']}, {r['status']})" for _p, r in found),
                          f"For example: /epic {verb} {found[0][1]['id']}"])
    path, run = found[0]
    with connect(path) as conn:
        if verb == "status":
            return format_status(chat_status(conn, run["id"]))
        if verb == "pause":
            return set_status_from_chat(conn, run["id"], "paused")
        if verb == "resume":
            return set_status_from_chat(conn, run["id"], "active")
        if verb == "abandon":
            from hermes_cli import kanban_run_abandon as abandon
            if not rest:
                return abandon.request_abandon(conn, run["id"])
            if [w.lower() for w in rest] != ["confirm"]:
                return f"To abandon run {run['id']}, reply /epic abandon {run['id']} confirm. Nothing was changed."
            if not named:
                return (f"Name the run to confirm: /epic abandon {run['id']} confirm. Nothing was changed.")
            return abandon.confirm_abandon(conn, run["id"])
        question_id = None
        if rest and (m := _QUESTION_NO.match(rest[0])) and conn.execute(
                "SELECT 1 FROM epic_run_questions WHERE run_id = ? AND id = ?", (run["id"], int(m.group(1))),
        ).fetchone():
            question_id, consumed = int(m.group(1)), consumed + 1
        text = _drop_words(raw, consumed)  # the answer as typed, line breaks included
        if not text:
            return "An answer needs text: /epic answer [<number>] <your answer>."
        return format_answer(run["id"], answer_question(conn, run["id"], text, question_id=question_id,
                                                        reply_key=reply_key))


__all__ = [
    "DEFER", "answer_handling", "answer_question", "chat_runs", "chat_status", "claim_send", "consume_answers",
    "format_answer", "format_status", "install", "mark_delivered", "note_attempt", "note_sent",
    "pending_questions", "register_answer_consumer", "register_non_blocking", "register_reask", "release_send",
    "run_command",
    "set_status_from_chat", "undelivered_messages",
]
