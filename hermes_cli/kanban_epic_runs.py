"""Epic runs on a Kanban board: the board-local run step and action records.

Design Decision 1 of ``beads-epic-runner``. Run state lives in five board
tables (see ``SCHEMA_SQL`` in :mod:`hermes_cli.kanban_db`). Two parts touch it:

* The **run step** (:func:`run_step`) runs under the board's dispatch lock on
  every dispatcher tick and at gateway startup. It reads and writes only the
  board database: it settles finished actions (accept, reject as stale, or
  hold as unknown), runs the registered decision phases, which reserve new
  actions, and records run events. It never calls anything external.
* The **executor** (:mod:`gateway.epic_run_executor`) runs reserved actions
  outside the lock. Its only writes are :func:`claim_actions`
  (reserved -> running) and :func:`record_action_result` (running ->
  finished), each a short compare-and-swap transaction.

Extension points for later phases:

* :func:`register_run_phase` adds a decision phase. Phases run in their
  ``order`` (then registration order) for each *active* run, inside the
  run's transaction, and reserve actions and record events through
  :class:`RunStepContext`. The built-in phases, their order and their one
  installer are in :mod:`hermes_cli.kanban_run_phases`.
* :func:`register_action_rules` adds, per action kind, an extra match check
  (on top of the expected-head check) and an ``on_accept`` callback that
  applies an accepted result in the same transaction.
* A phase registered with :data:`ENDED` among its statuses also runs for a
  run that has ended (``ended_at`` set), until it records
  :data:`END_SETTLED_EVENT` for that run (hermes-agent-dkt.66). The run's end
  cleanup is the one such phase (:mod:`hermes_cli.kanban_run_end_cleanup`); its
  ``closeout`` action, keyed ``closeout:end:<round>``, is claimable after the
  run ended because removing the run's own attempt checkouts is all it does.

Unknown outcomes (hermes-agent-dkt.11). An action whose outcome is unknown
(a lost acknowledgement, a handler that raised, a restart mid-action) is
never run again. The run step reserves a read-only *settle observation* for
it: an ``observe`` action under the key ``observe:settle:<id>:<round>``,
whose inputs name the action. The executor reads the external truth with the
observer registered for that action's kind and reports a verdict:
``succeeded`` or ``failed`` settles the action (then judged like any
result, so a moved head still rejects it, with the outcome recorded), and
``pending`` keeps it unknown until a later round. Rounds back off from
:data:`OBSERVE_RETRY_SECONDS` to :data:`OBSERVE_RETRY_MAX_SECONDS`. Settle
observations run whatever the run's state: a real external effect is
recorded even if the run was paused or has ended.
"""

from __future__ import annotations

import hashlib
import json
import logging
import secrets
import sqlite3
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Optional

_log = logging.getLogger(__name__)

ACTION_KINDS = (
    "observe", "claim", "close", "verify", "integrate", "publish", "deploy", "smoke",
    # The runner's commit of a run card's checkout after its worker exits
    # (hermes_cli.kanban_run_handoff). Never rerun: an interrupted commit is
    # settled by observing the checkout's HEAD.
    "commit",
    # Filing a handoff discovery in Beads (hermes_cli.kanban_run_discoveries).
    # Never rerun: an interrupted filing is settled by finding the issue by its
    # discovery ID.
    "file",
    # Cleaning up after delivery (hermes_cli.kanban_run_closeout): the run's attempt
    # checkouts and wt/ branches, and its Beads audit lines. Idempotent.
    "closeout",
)
# At most one of these per run at a time, counting held-unknown outcomes.
EXCLUSIVE_KINDS = frozenset({"integrate", "publish", "deploy"})
# Small bound on concurrent verify actions per run.
MAX_VERIFY_PER_RUN = 2
# Read-only kinds: an attempt interrupted by a restart is safely run again.
# Every other kind becomes ``unknown`` until an observation settles it.
RERUNNABLE_KINDS = frozenset({"observe", "verify", "smoke"})

OPEN_RUN_STATUSES = ("active", "paused")
# A phase status meaning "the run has ended" (``ended_at`` set), whatever its status column says.
ENDED = "ended"
# Recorded once an ended run needs no more end phases; until then it is stepped (hermes-agent-dkt.66).
END_SETTLED_EVENT = "run_end_settled"
# The ended run's cleanup (hermes_cli.kanban_run_end_cleanup): claimable after the run ended.
END_CLEANUP_PREFIX = "closeout:end:"
# Nothing outstanding and a required issue parked (hermes_cli.kanban_run_incomplete): the run keeps
# its identity, admits nothing and delivers nothing until it returns to ``active``.
INCOMPLETE = "incomplete"
OUTCOMES = ("succeeded", "failed", "unknown")
# Action statuses that still occupy an exclusive slot.
_EXCLUSIVE_BUSY = ("running", "finished", "unknown")

# Settle observations (see the module docstring).
SETTLE_OBSERVE_PREFIX = "observe:settle:"
OBSERVE_VERDICTS = ("succeeded", "failed", "pending")
OBSERVE_RETRY_SECONDS = 30
OBSERVE_RETRY_MAX_SECONDS = 600
# Settle observations still outstanding for their target.
_OBSERVE_OUTSTANDING = ("reserved", "running", "finished")

# Beads health checks (hermes-agent-y2n): observe actions keyed
# ``observe:beads_health:<n>:<trigger>``, claimable whatever the run's status
# so a run awaiting confirmation can be checked. See
# :mod:`hermes_cli.kanban_epic_run_beads_health`.
BEADS_HEALTH_OBSERVE_PREFIX = "observe:beads_health:"

# One identity per process. Startup recovery treats ``running`` actions held
# by any other identity as interrupted; this process's own are never touched.
EXECUTOR_INSTANCE_ID = f"exec-{uuid.uuid4().hex[:12]}"

_RUN_TABLES = (
    "epic_runs", "epic_run_requirements", "epic_run_actions",
    "epic_run_questions", "epic_run_events",
)

_CURRENT_HEAD = object()


def _now() -> int:
    return int(time.time())


def _canonical(value: Any) -> str:
    return json.dumps(value if value is not None else {}, sort_keys=True, separators=(",", ":"))


def _loads(text: Optional[str]) -> Any:
    if not text:
        return None
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return None


def _write_txn(conn: sqlite3.Connection, *, allow_nested: bool = False):
    from hermes_cli.kanban_db_connect import write_txn
    return write_txn(conn, allow_nested=allow_nested)


def action_key(kind: str, inputs: Optional[dict] = None, expected_head: Optional[str] = None) -> str:
    """Stable key for an action: the same kind, inputs and expected head
    always give the same key, so re-reserving one intent is a no-op."""
    digest = hashlib.sha256(
        _canonical({"kind": kind, "inputs": inputs or {}, "head": expected_head}).encode()
    ).hexdigest()[:20]
    return f"{kind}:{digest}"


def operation_id(run_id: str, key: str) -> str:
    """Idempotency token an executor hands to external systems for one action."""
    return f"{run_id}/{key}"


def settle_observe_key(target_id: int, round_: int) -> str:
    """Key of the ``round_``-th observation that settles action ``target_id``."""
    return f"{SETTLE_OBSERVE_PREFIX}{int(target_id)}:{int(round_)}"


def beads_health_observe_key(seq: int, trigger: str) -> str:
    """Key of a run's ``seq``-th Beads health check."""
    return f"{BEADS_HEALTH_OBSERVE_PREFIX}{int(seq)}:{trigger}"


def is_beads_health_observation(kind: str, key: str) -> bool:
    """True for an ``observe`` action that checks Beads health."""
    return kind == "observe" and str(key or "").startswith(BEADS_HEALTH_OBSERVE_PREFIX)


def is_settle_observation(kind: str, key: str) -> bool:
    """True for an ``observe`` action reserved to settle an unknown outcome."""
    return kind == "observe" and str(key or "").startswith(SETTLE_OBSERVE_PREFIX)


# --------------------------------------------------------------------------
# Runs and events
# --------------------------------------------------------------------------

def create_run(
    conn: sqlite3.Connection,
    *,
    epic_id: str,
    repo: Optional[str] = None,
    base_sha: Optional[str] = None,
    expected_head: Optional[str] = None,
    terms: Optional[dict] = None,
    origin: Optional[dict] = None,
    status: str = "active",
) -> str:
    """Insert a run row and its ``run_created`` event; return the run ID.

    Composes into a caller's write transaction (a savepoint), so the chat
    start can create the run with everything else in one transaction. At most
    one unfinished run per epic: a second raises ``sqlite3.IntegrityError``
    (index ``idx_epic_runs_one_unfinished``).
    """
    run_id = f"er_{secrets.token_hex(4)}"
    now = _now()
    with _write_txn(conn, allow_nested=True):
        conn.execute(
            "INSERT INTO epic_runs (id, epic_id, status, repo, base_sha, expected_head, "
            "terms, origin, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (run_id, epic_id, status, repo, base_sha, expected_head if expected_head else base_sha,
             _canonical(terms), _canonical(origin), now, now),
        )
        _insert_event(conn, run_id, "run_created", {"epic_id": epic_id, "base_sha": base_sha})
    return run_id


def get_run(conn: sqlite3.Connection, run_id: str) -> Optional[sqlite3.Row]:
    return conn.execute("SELECT * FROM epic_runs WHERE id = ?", (run_id,)).fetchone()


def set_run_status(conn: sqlite3.Connection, run_id: str, status: str) -> None:
    with _write_txn(conn):
        conn.execute(
            "UPDATE epic_runs SET status = ?, updated_at = ? WHERE id = ?", (status, _now(), run_id),
        )
        _insert_event(conn, run_id, "run_status", {"status": status})


def set_expected_head(conn: sqlite3.Connection, run_id: str, head: str, *, contains_from: bool = False) -> None:
    """Move the head every pending result must match, by any path other than an integration (which
    records its own move). The ``head_moved`` event records the head it moved ``from`` on every
    move. Pass ``contains_from=True`` only when the caller knows the new head contains the old one;
    otherwise readiness does not follow that link and asks Git instead (hermes-agent-dkt.47)."""
    with _write_txn(conn):
        row = conn.execute("SELECT expected_head FROM epic_runs WHERE id = ?", (run_id,)).fetchone()
        conn.execute(
            "UPDATE epic_runs SET expected_head = ?, updated_at = ? WHERE id = ?", (head, _now(), run_id),
        )
        _insert_event(conn, run_id, "head_moved", {
            "expected_head": head, "from": row["expected_head"] if row is not None else None,
            "contains_from": bool(contains_from)})


def _insert_event(
    conn: sqlite3.Connection, run_id: str, kind: str, payload: Any = None,
    action_id: Optional[int] = None,
) -> None:
    conn.execute(
        "INSERT INTO epic_run_events (run_id, kind, action_id, payload, created_at) "
        "VALUES (?, ?, ?, ?, ?)",
        (run_id, kind, action_id, None if payload is None else _canonical(payload), _now()),
    )


def list_events(conn: sqlite3.Connection, run_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM epic_run_events WHERE run_id = ? ORDER BY id", (run_id,),
    ).fetchall()


def list_actions(conn: sqlite3.Connection, run_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM epic_run_actions WHERE run_id = ? ORDER BY id", (run_id,),
    ).fetchall()


# --------------------------------------------------------------------------
# Questions
# --------------------------------------------------------------------------

def record_question(
    conn: sqlite3.Connection, run_id: str, question_key: str, body: str, *,
    kind: str = "question", task_id: Optional[str] = None, issue_id: Optional[str] = None,
) -> tuple[int, bool]:
    """Record a pending question for the run's chat; return ``(question_id, created)``.

    Runs inside the caller's write transaction. ``question_key`` is the
    question's identity within the run: recording the same key again returns
    the existing row and adds nothing. A new question also gets a
    ``question_recorded`` run event and its one chat message
    (:func:`record_message`), in the same transaction, so the message exists
    before any delivery is tried. ``task_id``/``issue_id`` name the card and
    issue it is about: answering it resumes only that issue.
    """
    created = conn.execute(
        "INSERT OR IGNORE INTO epic_run_questions (run_id, question_key, kind, body, created_at, "
        "task_id, issue_id) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (run_id, question_key, kind, body, _now(), task_id, issue_id),
    ).rowcount == 1
    question_id = int(conn.execute(
        "SELECT id FROM epic_run_questions WHERE run_id = ? AND question_key = ?",
        (run_id, question_key),
    ).fetchone()["id"])
    if created:
        _insert_event(conn, run_id, "question_recorded", {"question_id": question_id, "question_key": question_key})
        about = f" (issue {issue_id})" if issue_id else ""
        record_message(
            conn, run_id, f"question:{question_id}",
            f"Run {run_id} question #{question_id}{about}: {body}\n"
            f"Answer with /epic answer {question_id} <your answer>.",
            kind="question", question_id=question_id,
        )
    return question_id, created


def record_message(
    conn: sqlite3.Connection, run_id: str, key: str, body: str, *,
    kind: str, question_id: Optional[int] = None,
) -> tuple[str, bool]:
    """Record one message for the run's originating chat; return ``(message_id, created)``.

    Runs inside the caller's write transaction. The message ID is stable
    (``<run_id>:<key>``): recording the same key again adds nothing, and every
    delivery attempt, including one after a restart, carries the same ID, so
    the receiving chat removes duplicates by it.
    """
    message_id = f"{run_id}:{key}"
    created = conn.execute(
        "INSERT OR IGNORE INTO epic_run_messages (run_id, message_id, kind, question_id, body, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (run_id, message_id, kind, question_id, body, _now()),
    ).rowcount == 1
    return message_id, created


def list_questions(conn: sqlite3.Connection, run_id: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT * FROM epic_run_questions WHERE run_id = ? ORDER BY id", (run_id,),
    ).fetchall()


# --------------------------------------------------------------------------
# Extension registries
# --------------------------------------------------------------------------

RunPhase = Callable[["RunStepContext"], None]
ActionMatcher = Callable[[sqlite3.Row, sqlite3.Row], Optional[str]]
ActionAcceptor = Callable[["RunStepContext", sqlite3.Row], None]

_PHASES: dict[str, RunPhase] = {}
# Run statuses each phase runs for; a phase registered without any runs only for active runs.
_PHASE_STATUSES: dict[str, frozenset] = {}
_ACTIVE_ONLY = frozenset({"active"})
# Each phase's explicit place in a run step (hermes-agent-dkt.51); a phase without one runs after
# every ordered phase, in registration order.
_PHASE_ORDER: dict[str, int] = {}
_UNORDERED = float("inf")


@dataclass
class _ActionRules:
    match: Optional[ActionMatcher] = None
    on_accept: Optional[ActionAcceptor] = None


_ACTION_RULES: dict[str, _ActionRules] = {}


def register_run_phase(
    name: str, phase: RunPhase, *, statuses: Iterable[str] = ("active",), order: Optional[int] = None,
) -> None:
    """Add (or replace) a decision phase. Phases run in ascending ``order``
    for every unended run whose status is in ``statuses`` (active only, by
    default), inside that run's write transaction, after finished actions are
    settled. Phases without an order run after the ordered ones, in
    registration order. A phase must only read and write the board database;
    external work is reserved as an action."""
    _PHASES[name] = phase
    _PHASE_STATUSES[name] = frozenset(statuses)
    if order is None:
        _PHASE_ORDER.pop(name, None)
    else:
        _PHASE_ORDER[name] = int(order)


def unregister_run_phase(name: str) -> None:
    _PHASES.pop(name, None)
    _PHASE_STATUSES.pop(name, None)
    _PHASE_ORDER.pop(name, None)


def phase_names() -> list[str]:
    """The registered phases' names, in the order a run step runs them."""
    return [name for name, _ in _ordered_phases()]


def _ordered_phases() -> list[tuple[str, RunPhase]]:
    # sorted() is stable: phases with the same (or no) order keep registration order.
    return sorted(_PHASES.items(), key=lambda item: _PHASE_ORDER.get(item[0], _UNORDERED))


def register_action_rules(
    kind: str, *, match: Optional[ActionMatcher] = None,
    on_accept: Optional[ActionAcceptor] = None,
) -> None:
    """Per-kind result rules. ``match(run, action)`` returns a rejection reason
    when the action no longer matches the run, beyond the expected-head check.
    ``on_accept(ctx, action)`` applies an accepted result in the same
    transaction that accepts it."""
    if kind not in ACTION_KINDS:
        raise ValueError(f"unknown epic-run action kind {kind!r}")
    _ACTION_RULES[kind] = _ActionRules(match=match, on_accept=on_accept)


def unregister_action_rules(kind: str) -> None:
    _ACTION_RULES.pop(kind, None)


# --------------------------------------------------------------------------
# The run step
# --------------------------------------------------------------------------

@dataclass
class RunStepResult:
    runs: int = 0
    reserved: list[int] = field(default_factory=list)
    accepted: list[int] = field(default_factory=list)
    rejected: list[int] = field(default_factory=list)
    unknown: list[int] = field(default_factory=list)
    requeued: list[int] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


@dataclass
class RunStepContext:
    """What a phase sees: the board connection (inside the run's write
    transaction), the run row, and helpers to reserve actions and record
    events."""

    conn: sqlite3.Connection
    run: sqlite3.Row
    now: int
    startup: bool
    result: RunStepResult
    # Effects that must not run inside the run's transaction (signalling a worker): run once it
    # commits, never when it rolls back (hermes-agent-dkt.72).
    committed: list[Callable[[], Any]] = field(default_factory=list)

    @property
    def run_id(self) -> str:
        return self.run["id"]

    def after_commit(self, fn: Callable[[], Any]) -> None:
        """Run ``fn`` once this run's transaction has committed (a rollback drops it)."""
        self.committed.append(fn)

    def reserve(
        self, kind: str, *, inputs: Optional[dict] = None,
        expected_head: Any = _CURRENT_HEAD, key: Optional[str] = None,
    ) -> Optional[int]:
        """Reserve an action; return its ID, or None if one with the same key
        already exists (whatever its status). ``expected_head`` defaults to
        the run's current expected head."""
        if kind not in ACTION_KINDS:
            raise ValueError(f"unknown epic-run action kind {kind!r}")
        head = self.run["expected_head"] if expected_head is _CURRENT_HEAD else expected_head
        key = key or action_key(kind, inputs, head)
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO epic_run_actions (run_id, action_key, kind, status, "
            "expected_head, inputs, reserved_at) VALUES (?, ?, ?, 'reserved', ?, ?, ?)",
            (self.run_id, key, kind, head, _canonical(inputs), self.now),
        )
        if cur.rowcount != 1:
            return None
        action_id = int(cur.lastrowid)
        _insert_event(self.conn, self.run_id, "action_reserved", {"kind": kind, "key": key}, action_id)
        self.result.reserved.append(action_id)
        return action_id

    def event(self, kind: str, payload: Any = None, *, action_id: Optional[int] = None) -> None:
        _insert_event(self.conn, self.run_id, kind, payload, action_id)

    def actions(self, *statuses: str) -> list[sqlite3.Row]:
        sql = "SELECT * FROM epic_run_actions WHERE run_id = ?"
        args: list[Any] = [self.run_id]
        if statuses:
            sql += f" AND status IN ({','.join('?' * len(statuses))})"
            args.extend(statuses)
        return self.conn.execute(sql + " ORDER BY id", args).fetchall()


def _run_tables_present(conn: sqlite3.Connection) -> bool:
    row = conn.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table' AND name IN "
        f"({','.join('?' * len(_RUN_TABLES))})", _RUN_TABLES,
    ).fetchone()
    return bool(row) and int(row[0]) == len(_RUN_TABLES)


def _end_phases_registered() -> bool:
    return any(ENDED in _PHASE_STATUSES.get(name, _ACTIVE_ONLY) for name in _PHASES)


def _runs_needing_step(conn: sqlite3.Connection) -> list[str]:
    """Open runs, plus closed runs that still have results to record or
    unknown outcomes to settle (a real external effect is recorded whatever
    the run's state), plus ended runs not yet settled by the end phases."""
    sql = ("SELECT id FROM epic_runs WHERE ended_at IS NULL "
           "UNION SELECT run_id FROM epic_run_actions "
           "WHERE status IN ('running', 'finished', 'unknown')")
    args: tuple = ()
    if _end_phases_registered():
        sql += (" UNION SELECT r.id FROM epic_runs r WHERE r.ended_at IS NOT NULL AND NOT EXISTS "
                "(SELECT 1 FROM epic_run_events e WHERE e.run_id = r.id AND e.kind = ?)")
        args = (END_SETTLED_EVENT,)
    return [r[0] for r in conn.execute(sql + " ORDER BY 1", args).fetchall()]


def run_step(
    conn: sqlite3.Connection, *, startup: bool = False, now: Optional[int] = None,
) -> RunStepResult:
    """One board-local run step. The caller holds the board's dispatch lock.

    No-op (a single read) on a board without runs. Each run is stepped in its
    own write transaction, so a crash mid-step leaves that run exactly as it
    was and a failing run never blocks the others or the dispatcher tick.
    """
    result = RunStepResult()
    try:
        run_ids = _runs_needing_step(conn)
    except sqlite3.OperationalError:
        if not _run_tables_present(conn):
            return result  # a board opened before the tables existed
        raise
    stamp = _now() if now is None else now
    for run_id in run_ids:
        # Per-run tally, merged only once the run's transaction commits.
        tally = RunStepResult()
        ctx = None
        try:
            with _write_txn(conn):
                run = get_run(conn, run_id)
                if run is None:
                    continue
                tally.runs = 1
                ctx = RunStepContext(conn=conn, run=run, now=stamp, startup=startup, result=tally)
                if startup:
                    _recover_interrupted_actions(ctx)
                _settle_finished_actions(ctx)
                _request_observations(ctx)
                if run["ended_at"] is None:
                    for name, phase in _ordered_phases():
                        if run["status"] in _PHASE_STATUSES.get(name, _ACTIVE_ONLY):
                            phase(ctx)
                else:
                    for name, phase in _ordered_phases():
                        if ENDED in _PHASE_STATUSES.get(name, _ACTIVE_ONLY):
                            phase(ctx)
        except Exception as exc:
            _log.exception("epic run step failed for run %s", run_id)
            result.errors.append(f"{run_id}: {exc}")
            continue
        for fn in (ctx.committed if ctx is not None else ()):
            try:
                fn()
            except Exception as exc:  # one failed effect must not cost the others or the tick
                _log.exception("epic run %s: an after-commit effect failed", run_id)
                result.errors.append(f"{run_id}: after commit: {exc}")
        result.runs += tally.runs
        for name in ("reserved", "accepted", "rejected", "unknown", "requeued"):
            getattr(result, name).extend(getattr(tally, name))
    return result


def run_step_locked(
    conn: sqlite3.Connection, *, board: Optional[str] = None, startup: bool = False,
) -> Optional[RunStepResult]:
    """Take the board's dispatch lock and run the step; None if the lock is
    held elsewhere (that holder's tick runs the step). Used at gateway
    startup; dispatcher ticks call :func:`run_step` inside their own lock."""
    from hermes_cli import kanban_db as _kb
    from hermes_cli import kanban_db_connect as _kbc
    db_path = _kb.kanban_db_path(board=board)
    with _kbc._dispatch_tick_lock(db_path) as held:
        if not held:
            return None
        return run_step(conn, startup=startup)


def _recover_interrupted_actions(ctx: RunStepContext) -> None:
    """At startup, ``running`` actions held by another executor identity were
    interrupted. Read-only kinds go back to ``reserved`` (same row, same key);
    any other kind is held as ``unknown``: the effect may have happened."""
    for action in ctx.conn.execute(
        "SELECT * FROM epic_run_actions WHERE run_id = ? AND status = 'running' "
        "AND COALESCE(executor_id, '') != ?", (ctx.run_id, EXECUTOR_INSTANCE_ID),
    ).fetchall():
        if action["kind"] in RERUNNABLE_KINDS:
            ctx.conn.execute(
                "UPDATE epic_run_actions SET status = 'reserved', executor_id = NULL, "
                "started_at = NULL WHERE id = ? AND status = 'running'", (action["id"],),
            )
            ctx.event("action_requeued", {"kind": action["kind"], "reason": "interrupted"},
                      action_id=action["id"])
            ctx.result.requeued.append(action["id"])
        else:
            _hold_unknown(ctx, action, "interrupted by restart; awaiting observation")


def _hold_unknown(ctx: RunStepContext, action: sqlite3.Row, reason: str) -> None:
    ctx.conn.execute(
        "UPDATE epic_run_actions SET status = 'unknown', outcome = 'unknown', reason = ?, "
        "settled_at = ? WHERE id = ?", (reason, ctx.now, action["id"]),
    )
    ctx.event("action_unknown", {"kind": action["kind"], "reason": reason}, action_id=action["id"])
    ctx.result.unknown.append(action["id"])


def mismatch_reason(run: sqlite3.Row, action: sqlite3.Row) -> Optional[str]:
    """Why ``action`` no longer matches ``run``, or None if it still does."""
    expected = action["expected_head"]
    if expected is not None and expected != run["expected_head"]:
        return f"stale: expected head {expected} but the run is at {run['expected_head']}"
    rules = _ACTION_RULES.get(action["kind"])
    if rules is not None and rules.match is not None:
        return rules.match(run, action)
    return None


def _settle_finished_actions(ctx: RunStepContext) -> None:
    for action in ctx.actions("finished"):
        if is_settle_observation(action["kind"], action["action_key"]):
            _apply_observation(ctx, action)
            continue
        if action["outcome"] not in ("succeeded", "failed"):
            _hold_unknown(ctx, action, action["reason"] or "outcome unknown")
            continue
        _judge(ctx, action)


def _judge(ctx: RunStepContext, action: sqlite3.Row) -> None:
    """Accept a succeeded/failed result that still matches the run, or
    reject it with the reason (the reported outcome stays recorded)."""
    reason = mismatch_reason(ctx.run, action)
    if reason is not None:
        ctx.conn.execute(
            "UPDATE epic_run_actions SET status = 'rejected', reason = ?, settled_at = ? "
            "WHERE id = ?", (reason, ctx.now, action["id"]),
        )
        ctx.event("action_rejected", {"kind": action["kind"], "reason": reason},
                  action_id=action["id"])
        ctx.result.rejected.append(action["id"])
        return
    ctx.conn.execute(
        "UPDATE epic_run_actions SET status = 'accepted', settled_at = ? WHERE id = ?",
        (ctx.now, action["id"]),
    )
    ctx.event("action_accepted", {"kind": action["kind"], "outcome": action["outcome"]},
              action_id=action["id"])
    ctx.result.accepted.append(action["id"])
    rules = _ACTION_RULES.get(action["kind"])
    if rules is not None and rules.on_accept is not None:
        rules.on_accept(ctx, action)


def _apply_observation(ctx: RunStepContext, observe: sqlite3.Row) -> None:
    """Record a finished settle observation and apply its verdict to the
    unknown action it names. An observation that could not be read, or
    whose verdict is ``pending``, leaves the action unknown."""
    ctx.conn.execute(
        "UPDATE epic_run_actions SET status = 'accepted', settled_at = ? WHERE id = ?",
        (ctx.now, observe["id"]),
    )
    ctx.event("action_accepted", {"kind": "observe", "outcome": observe["outcome"]},
              action_id=observe["id"])
    ctx.result.accepted.append(observe["id"])

    target_id = action_inputs(observe).get("settles")
    target = ctx.conn.execute(
        "SELECT * FROM epic_run_actions WHERE id = ? AND run_id = ?", (target_id, ctx.run_id),
    ).fetchone()
    if target is None or target["status"] != "unknown":
        ctx.event("observation_ignored", {
            "observe_id": observe["id"], "settles": target_id,
            "reason": "no unknown action to settle",
        })
        return
    observed = action_result(observe)
    verdict = observed.get("verdict") if observe["outcome"] == "succeeded" else None
    if verdict not in ("succeeded", "failed"):
        ctx.event("observation_inconclusive", {
            "kind": target["kind"], "observe_id": observe["id"],
            "reason": observe["reason"] or "observation could not settle the outcome",
        }, action_id=target["id"])
        return
    result = action_result(target)
    result["observation"] = observed.get("observed") or {}
    reason = observe["reason"] or f"settled by observation {observe['id']}"
    ctx.conn.execute(
        "UPDATE epic_run_actions SET outcome = ?, result = ?, reason = ? WHERE id = ?",
        (verdict, _canonical(result), reason, target["id"]),
    )
    ctx.event("action_settled", {
        "kind": target["kind"], "outcome": verdict, "observe_id": observe["id"],
    }, action_id=target["id"])
    _judge(ctx, ctx.conn.execute(
        "SELECT * FROM epic_run_actions WHERE id = ?", (target["id"],),
    ).fetchone())


def _request_observations(ctx: RunStepContext) -> None:
    """Reserve a settle observation for each unknown action that has none
    outstanding, backing off between inconclusive rounds. The unknown action
    itself is never reserved, claimed or run again."""
    for target in ctx.actions("unknown"):
        if target["kind"] == "observe":
            continue
        prior = ctx.conn.execute(
            "SELECT status, settled_at FROM epic_run_actions WHERE run_id = ? "
            "AND action_key LIKE ? ORDER BY id",
            (ctx.run_id, f"{SETTLE_OBSERVE_PREFIX}{int(target['id'])}:%"),
        ).fetchall()
        if any(p["status"] in _OBSERVE_OUTSTANDING for p in prior):
            continue
        if prior:
            wait = min(OBSERVE_RETRY_SECONDS * 2 ** (len(prior) - 1), OBSERVE_RETRY_MAX_SECONDS)
            if ctx.now < (prior[-1]["settled_at"] or 0) + wait:
                continue
        round_ = len(prior) + 1
        ctx.reserve(
            "observe",
            inputs={
                "settles": target["id"],
                "kind": target["kind"],
                "action_key": target["action_key"],
                "operation_id": operation_id(ctx.run_id, target["action_key"]),
                "expected_head": target["expected_head"],
                "inputs": action_inputs(target),
                "round": round_,
            },
            expected_head=None,
            key=settle_observe_key(target["id"], round_),
        )


# --------------------------------------------------------------------------
# Executor side: claim and report (short CAS transactions, no dispatch lock)
# --------------------------------------------------------------------------

def claim_actions(
    conn: sqlite3.Connection,
    *,
    executor_id: str = EXECUTOR_INSTANCE_ID,
    kinds: Optional[Iterable[str]] = None,
    limit: Optional[int] = None,
    max_verify_per_run: int = MAX_VERIFY_PER_RUN,
    settle_observations: bool = False,
) -> list[sqlite3.Row]:
    """Move reserved actions of active runs to ``running`` for this executor.

    Honours the per-run limits: one exclusive action (integrate, publish,
    deploy) at a time, counting finished and unknown ones, and at most
    ``max_verify_per_run`` running verify actions. ``kinds`` restricts the
    claim to kinds the executor can run; others stay reserved.

    Settle observations are claimed only with ``settle_observations``, and
    then whatever the run's state (they are reads that record real effects).
    Beads health checks are claimed whatever the run's status while the run
    has not ended, so a run awaiting confirmation can be checked. An ended
    run's cleanup (``closeout:end:``) is claimed only once the run has ended.
    """
    if limit is not None and limit <= 0:
        return []
    allowed = set(kinds) if kinds is not None else None
    claimed: list[sqlite3.Row] = []
    now = _now()
    with _write_txn(conn):
        candidates = conn.execute(
            "SELECT a.* FROM epic_run_actions a JOIN epic_runs r ON r.id = a.run_id "
            "WHERE a.status = 'reserved' AND ((r.status = 'active' AND r.ended_at IS NULL) "
            "OR (a.kind = 'observe' AND a.action_key LIKE ?) "
            "OR (a.kind = 'observe' AND a.action_key LIKE ? AND r.ended_at IS NULL) "
            "OR (a.kind = 'closeout' AND a.action_key LIKE ? AND r.ended_at IS NOT NULL)) ORDER BY a.id",
            (SETTLE_OBSERVE_PREFIX + "%", BEADS_HEALTH_OBSERVE_PREFIX + "%", END_CLEANUP_PREFIX + "%"),
        ).fetchall()
        busy_exclusive: dict[str, int] = {}
        running_verify: dict[str, int] = {}
        for row in conn.execute(
            "SELECT run_id, kind, status FROM epic_run_actions WHERE status IN "
            f"({','.join('?' * len(_EXCLUSIVE_BUSY))})", _EXCLUSIVE_BUSY,
        ):
            if row["kind"] in EXCLUSIVE_KINDS:
                busy_exclusive[row["run_id"]] = busy_exclusive.get(row["run_id"], 0) + 1
            elif row["kind"] == "verify" and row["status"] == "running":
                running_verify[row["run_id"]] = running_verify.get(row["run_id"], 0) + 1
        for action in candidates:
            if limit is not None and len(claimed) >= limit:
                break
            kind, run_id = action["kind"], action["run_id"]
            if is_settle_observation(kind, action["action_key"]):
                if not settle_observations:
                    continue
            elif allowed is not None and kind not in allowed:
                continue
            if kind in EXCLUSIVE_KINDS and busy_exclusive.get(run_id, 0) >= 1:
                continue
            if kind == "verify" and running_verify.get(run_id, 0) >= max_verify_per_run:
                continue
            cur = conn.execute(
                "UPDATE epic_run_actions SET status = 'running', executor_id = ?, started_at = ?, "
                "attempts = attempts + 1 WHERE id = ? AND status = 'reserved'",
                (executor_id, now, action["id"]),
            )
            if cur.rowcount != 1:
                continue
            if kind in EXCLUSIVE_KINDS:
                busy_exclusive[run_id] = busy_exclusive.get(run_id, 0) + 1
            elif kind == "verify":
                running_verify[run_id] = running_verify.get(run_id, 0) + 1
            claimed.append(conn.execute(
                "SELECT * FROM epic_run_actions WHERE id = ?", (action["id"],),
            ).fetchone())
    return claimed


def record_action_result(
    conn: sqlite3.Connection,
    action_id: int,
    *,
    outcome: str,
    result: Optional[dict] = None,
    reason: Optional[str] = None,
    executor_id: str = EXECUTOR_INSTANCE_ID,
) -> bool:
    """Record what the executor saw. Only the executor that holds the action
    can report it; the run step decides on the next tick whether it is
    accepted. Returns False if the action is no longer this executor's."""
    if outcome not in OUTCOMES:
        outcome, reason = "unknown", reason or f"invalid outcome {outcome!r}"
    with _write_txn(conn):
        cur = conn.execute(
            "UPDATE epic_run_actions SET status = 'finished', outcome = ?, result = ?, reason = ?, "
            "finished_at = ? WHERE id = ? AND status = 'running' AND executor_id = ?",
            (outcome, _canonical(result), reason, _now(), action_id, executor_id),
        )
        return cur.rowcount == 1


def action_inputs(action: sqlite3.Row) -> dict:
    return _loads(action["inputs"]) or {}


def action_result(action: sqlite3.Row) -> dict:
    return _loads(action["result"]) or {}


__all__ = [
    "ACTION_KINDS",
    "BEADS_HEALTH_OBSERVE_PREFIX",
    "ENDED",
    "END_CLEANUP_PREFIX",
    "END_SETTLED_EVENT",
    "EXCLUSIVE_KINDS",
    "EXECUTOR_INSTANCE_ID",
    "INCOMPLETE",
    "MAX_VERIFY_PER_RUN",
    "OBSERVE_RETRY_MAX_SECONDS",
    "OBSERVE_RETRY_SECONDS",
    "OBSERVE_VERDICTS",
    "RERUNNABLE_KINDS",
    "SETTLE_OBSERVE_PREFIX",
    "RunStepContext",
    "RunStepResult",
    "action_inputs",
    "action_key",
    "action_result",
    "beads_health_observe_key",
    "claim_actions",
    "create_run",
    "get_run",
    "is_beads_health_observation",
    "is_settle_observation",
    "list_actions",
    "list_events",
    "mismatch_reason",
    "operation_id",
    "phase_names",
    "record_action_result",
    "record_message",
    "register_action_rules",
    "register_run_phase",
    "run_step",
    "run_step_locked",
    "set_expected_head",
    "set_run_status",
    "settle_observe_key",
    "unregister_action_rules",
    "unregister_run_phase",
]
