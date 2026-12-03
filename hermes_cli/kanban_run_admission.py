"""One admission check on every run-card claim path (hermes-agent-dkt.15).

Design Decision 11 of ``beads-epic-runner``: parallel by rule, through one admission check.

Every claim of a run card goes through :func:`check_claim`. It is called from the one place
both claim functions open an attempt (``kanban_db._claim_and_open_run``), so the dispatcher's
ready and review lanes, ``hermes kanban claim``, the dashboard's "dispatch now" and any
external lane that pulls through ``kanban_db.claim_task`` all meet the same check, inside the
claim's own write transaction. Ordinary cards are never affected.

A claim is refused, with a named reason, when:

* the run is paused (``paused``) or no longer active (``run_not_active``);
* the card was stopped by a cancellation and not explicitly unblocked (``stopped``);
* a prerequisite issue is not yet integrated into the run's head (``dependency``,
  :func:`hermes_cli.kanban_run_release.unmet_for_task`): a done card alone releases nothing;
* Beads is unhealthy (``beads_unavailable``), through :func:`register_beads_health_check`
  (bead 2.3 supplies the check; with none registered Beads counts as healthy), or another
  registered check refuses (:func:`register_admission_check`, e.g. a Beads claim not yet
  confirmed);
* a Beads write of the run has an unknown result (``write_unknown``, bead 1.8): the run settles
  it by observation before it admits new work;
* its worker route is withdrawn: not approved, not in the plan, not qualified, or not resolving
  to its approved endpoint and credential source (``route_unavailable``, bead 6.1);
* its declared scope overlaps a running card of the run, or either is unscoped
  (``scope_overlap``): unscoped issues run alone. Scope is a scheduling estimate, not a
  boundary;
* the run's width limit is reached (``lane_cap``, ``terms["width_limit"]``; absent = none);
* a host, board or profile limit is reached (``host_limit``, ``board_limit``,
  ``profile_limit``). These are named waiting reasons, never faults.

Parallel reservation falls out of the dispatcher tick: it claims every ready row in order, each
claim re-reads the running writers, so every non-overlapping ready issue is admitted on the same
tick up to the width limit and the capacity. Each admission records a ``card_admitted`` run event
with the writer count, which gives the peak observed overlap.

:func:`parallelism_status` is the data the chat status (bead 5.1) shows: current writers, the
actual reason the next issue waits, and peak overlap. A free lane with ready work and no reason
is a fault; :func:`log_parallelism_faults` logs it once per waiting card after each tick.
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import logging
import sqlite3
from dataclasses import asdict, dataclass
from typing import Any, Callable, Iterable, Iterator, Optional

_log = logging.getLogger(__name__)

PAUSED = "paused"
RUN_NOT_ACTIVE = "run_not_active"
STOPPED = "stopped"
BEADS_UNAVAILABLE = "beads_unavailable"
SCOPE_OVERLAP = "scope_overlap"
LANE_CAP = "lane_cap"
HOST_LIMIT = "host_limit"
BOARD_LIMIT = "board_limit"
PROFILE_LIMIT = "profile_limit"
MEMORY_PRESSURE = "memory_pressure"
# Beads claims (bead 2.6): another actor holds the issue, or the run's claim is not confirmed yet.
OWNER_CLAIM = "owner_claim"
CLAIM_UNCONFIRMED = "claim_unconfirmed"
# Store outages (bead 1.8): a Beads write's result is unknown, so the run reconciles first.
WRITE_UNKNOWN = "write_unknown"
# Status-only reasons: dispatcher gates that hold a card before any claim is tried.
DEPENDENCY = "dependency"
COOLDOWN = "cooldown"
UNASSIGNED = "unassigned"
NONSPAWNABLE = "nonspawnable"
# A free lane, ready work, and nothing holding it back.
NO_REASON = "none"

# Named capacity limits: a card waiting on one of these is never a fault.
CAPACITY_REASONS = frozenset({HOST_LIMIT, BOARD_LIMIT, PROFILE_LIMIT, MEMORY_PRESSURE})

WIDTH_TERM = "width_limit"
ADMITTED_EVENT = "card_admitted"
FAULT_EVENT = "parallelism_fault"


@dataclass(frozen=True)
class Refusal:
    reason: str
    detail: str
    run_id: Optional[str] = None
    issue_id: Optional[str] = None

    def as_payload(self) -> dict:
        return {k: v for k, v in asdict(self).items() if v is not None}


# --------------------------------------------------------------------------
# Capacity: the dispatcher tick's own limits, else the configured ones
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class Capacity:
    max_in_progress: Optional[int] = None  # host: running workers on every board
    max_spawn: Optional[int] = None  # this board
    max_in_progress_per_profile: Optional[int] = None
    board: Optional[str] = None


_TICK_CAPACITY: contextvars.ContextVar[Optional[Capacity]] = contextvars.ContextVar(
    "kanban_run_admission_tick_capacity", default=None,
)


@contextlib.contextmanager
def tick_capacity(capacity: Capacity) -> Iterator[None]:
    """Claims inside the block judge capacity by the dispatcher tick's own limits."""
    token = _TICK_CAPACITY.set(capacity)
    try:
        yield
    finally:
        _TICK_CAPACITY.reset(token)


def configured_capacity(board: Optional[str] = None) -> Capacity:
    """The limits a dispatcher would apply, from ``kanban.*`` config (same rules as the
    gateway and ``hermes kanban dispatch``): for claims made outside a dispatcher tick."""
    from hermes_cli import kanban_db_dispatch as kbd
    try:
        from hermes_cli.config import load_config_readonly
        cfg = (load_config_readonly() or {}).get("kanban") or {}
    except Exception:
        cfg = {}
    if not isinstance(cfg, dict):
        cfg = {}
    return Capacity(
        max_in_progress=kbd.resolve_max_in_progress(kbd._positive_int(cfg.get("max_in_progress"), None)),
        max_spawn=kbd._positive_int(cfg.get("max_spawn"), None),
        max_in_progress_per_profile=kbd._positive_int(cfg.get("max_in_progress_per_profile"), None),
        board=board,
    )


def current_capacity() -> Capacity:
    return _TICK_CAPACITY.get() or configured_capacity()


# --------------------------------------------------------------------------
# Extra checks (Beads health, claim confirmation)
# --------------------------------------------------------------------------

AdmissionCheck = Callable[[sqlite3.Connection, sqlite3.Row], Optional[str]]
_CHECKS: dict[str, tuple[str, AdmissionCheck]] = {}
_BEADS_HEALTH = "beads_health"
# Store outages (bead 1.8): an unknown Beads write is named before any other registered check.
_STORE_WRITE_UNKNOWN = "store_write_unknown"
_CHECK_ORDER = {_BEADS_HEALTH: 0, _STORE_WRITE_UNKNOWN: 1}


def register_admission_check(name: str, check: AdmissionCheck, *, reason: Optional[str] = None) -> None:
    """Add (or replace) a check. ``check(conn, member)`` returns None to admit, or a detail
    string that refuses with ``reason`` (default: ``name``). ``member`` carries the run's
    ``run_id``, ``run_status``, ``terms`` and the requirement's ``issue_id``, ``scope`` and
    ``task_id``. A check that raises refuses (fail closed). Checks must only read."""
    _CHECKS[name] = (reason or name, check)


def unregister_admission_check(name: str) -> None:
    _CHECKS.pop(name, None)


def register_beads_health_check(check: AdmissionCheck) -> None:
    """The Beads health hook (bead 2.3). None registered: Beads counts as healthy."""
    register_admission_check(_BEADS_HEALTH, check, reason=BEADS_UNAVAILABLE)


_DEFAULT_CHECKS_INSTALLED = False


def _install_default_checks() -> None:
    """Install the built-in checks once, on every claim path (gateway, CLI, daemon)."""
    global _DEFAULT_CHECKS_INSTALLED
    if _DEFAULT_CHECKS_INSTALLED:
        return
    _DEFAULT_CHECKS_INSTALLED = True
    if _BEADS_HEALTH not in _CHECKS:
        from hermes_cli.kanban_epic_run_beads_health import install_admission_check
        install_admission_check()
    # A run card waits until its issue's Beads claim is confirmed (bead 2.6).
    from hermes_cli.kanban_epic_run_beads_claims import install_admission_checks
    install_admission_checks()
    # A Beads write with an unknown result holds new work until it is settled (bead 1.8).
    from hermes_cli.kanban_run_store_outage import install_admission_check as install_outage_check
    install_outage_check()
    # A run card's worker route must be approved, in the plan, qualified and resolve as approved (bead 6.1).
    from hermes_cli.kanban_epic_run_routes import install_admission_check as install_route_check
    install_route_check()
    # A confirmed provider outage holds its route's cards until the route is back or moved (bead 6.3).
    from hermes_cli.kanban_provider_outages import install_admission_check as install_outage_check
    install_outage_check()


def _registered_checks() -> list[tuple[str, str, AdmissionCheck]]:
    _install_default_checks()
    ordered = sorted(_CHECKS.items(), key=lambda item: _CHECK_ORDER.get(item[0], 2))
    return [(name, reason, check) for name, (reason, check) in ordered]


# --------------------------------------------------------------------------
# Scope
# --------------------------------------------------------------------------

def set_requirement_scope(
    conn: sqlite3.Connection, run_id: str, issue_id: str, paths: Optional[Iterable[str]],
) -> None:
    """Record an issue's declared scope (repository paths; None or empty = unscoped).
    Composes into a caller's write transaction (the chat start sets every scope in its own)."""
    from hermes_cli.kanban_db_connect import write_txn
    clean = normalise_scope(paths)
    with write_txn(conn, allow_nested=True):
        conn.execute(
            "UPDATE epic_run_requirements SET scope = ? WHERE run_id = ? AND issue_id = ?",
            (json.dumps(clean) if clean else None, run_id, issue_id),
        )


def normalise_scope(paths: Optional[Iterable[str]]) -> list[str]:
    """Sorted, de-duplicated repository paths without surrounding slashes."""
    return sorted({p.strip().strip("/") for p in (paths or ()) if p and p.strip().strip("/")})


def _scope(value: Optional[str]) -> tuple[str, ...]:
    try:
        parsed = json.loads(value) if value else []
    except (TypeError, ValueError):
        return ()
    if not isinstance(parsed, list):
        return ()
    return tuple(str(p).strip().strip("/") for p in parsed if str(p).strip().strip("/"))


def scopes_overlap(a: Iterable[str], b: Iterable[str]) -> bool:
    """True when a path of one scope equals, contains or lies inside a path of the other."""
    def inside(x: str, y: str) -> bool:
        return x == y or x.startswith(y + "/")
    return any(inside(x, y) or inside(y, x) for x in a for y in b)


# --------------------------------------------------------------------------
# The admission check
# --------------------------------------------------------------------------

_MEMBER_SQL = (
    "SELECT r.run_id AS run_id, r.issue_id AS issue_id, r.scope AS scope, r.task_id AS task_id, "
    "e.status AS run_status, e.ended_at AS ended_at, e.terms AS terms "
    "FROM epic_run_requirements r JOIN epic_runs e ON e.id = r.run_id "
)


def _member(conn: sqlite3.Connection, task_id: str) -> Optional[sqlite3.Row]:
    try:
        return conn.execute(_MEMBER_SQL + "WHERE r.task_id = ? ORDER BY r.id DESC LIMIT 1",
                            (str(task_id),)).fetchone()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc) or "no such column" in str(exc):
            return None  # a board without (current) run tables has no run cards
        raise


def _writers(conn: sqlite3.Connection, run_id: str, *, exclude: Optional[str] = None) -> list[sqlite3.Row]:
    """Running cards of the run, in claim order."""
    return conn.execute(
        "SELECT r.issue_id AS issue_id, r.scope AS scope, t.id AS task_id, t.assignee AS assignee, "
        "t.started_at AS started_at, t.current_run_id AS attempt "
        "FROM epic_run_requirements r JOIN tasks t ON t.id = r.task_id "
        "WHERE r.run_id = ? AND t.status = 'running' AND t.id IS NOT ? ORDER BY t.started_at, t.id",
        (run_id, exclude),
    ).fetchall()


def width_limit(terms: Optional[str]) -> Optional[int]:
    try:
        value = (json.loads(terms) if terms else {}).get(WIDTH_TERM)
        value = int(value)
    except (AttributeError, TypeError, ValueError):
        return None
    return value if value >= 1 else None


def _stopped(conn: sqlite3.Connection, task_id: str) -> bool:
    """The newest block/unblock is a cancellation's sticky ``stopped`` block."""
    row = conn.execute(
        "SELECT kind, payload FROM task_events WHERE task_id = ? AND kind IN ('blocked', 'unblocked') "
        "ORDER BY id DESC LIMIT 1", (task_id,),
    ).fetchone()
    if row is None or row["kind"] != "blocked":
        return False
    try:
        return bool(json.loads(row["payload"] or "{}").get("stopped"))
    except (TypeError, ValueError, AttributeError):
        return False


def _capacity_refusal(
    conn: sqlite3.Connection, task_id: str, capacity: Capacity,
) -> Optional[tuple[str, str]]:
    from hermes_cli import kanban_db_dispatch as kbd
    here = None
    if capacity.max_spawn is not None or capacity.max_in_progress is not None:
        here = kbd.count_running_tasks(conn)
    if capacity.max_in_progress is not None:
        total = here + kbd.count_running_tasks_other_boards(capacity.board)
        if total >= capacity.max_in_progress:
            return HOST_LIMIT, (f"host limit kanban.max_in_progress={capacity.max_in_progress} reached "
                                f"({total} running on this host)")
    if capacity.max_spawn is not None and here >= capacity.max_spawn:
        return BOARD_LIMIT, f"board limit max_spawn={capacity.max_spawn} reached ({here} running on this board)"
    cap = capacity.max_in_progress_per_profile
    if cap is not None:
        row = conn.execute("SELECT assignee FROM tasks WHERE id = ?", (task_id,)).fetchone()
        assignee = row["assignee"] if row else None
        if assignee:
            busy = int(conn.execute("SELECT COUNT(*) FROM tasks WHERE status = 'running' AND assignee = ?",
                                    (assignee,)).fetchone()[0])
            if busy >= cap:
                return PROFILE_LIMIT, (f"profile limit kanban.max_in_progress_per_profile={cap} reached "
                                       f"for {assignee} ({busy} running)")
    return None


def check_claim(
    conn: sqlite3.Connection, task_id: str, *, capacity: Optional[Capacity] = None,
) -> Optional[Refusal]:
    """The one admission check. None admits (or ``task_id`` is not a run card); otherwise the
    refusal names its reason. Read-only, so status can ask the same question."""
    member = _member(conn, task_id)
    if member is None:
        return None
    run_id, issue_id = member["run_id"], member["issue_id"]

    def refuse(reason: str, detail: str) -> Refusal:
        return Refusal(reason, detail, run_id=run_id, issue_id=issue_id)

    if member["run_status"] != "active" or member["ended_at"] is not None:
        if member["run_status"] == "paused":
            return refuse(PAUSED, f"run {run_id} is paused")
        return refuse(RUN_NOT_ACTIVE, f"run {run_id} is {member['run_status']}")
    if _stopped(conn, task_id):
        return refuse(STOPPED, f"card {task_id} was stopped; unblock it to run again")
    # A dependant runs only on code that contains its prerequisites (hermes-agent-dkt.22): done alone is not enough.
    from hermes_cli.kanban_run_release import unmet_for_task
    waiting = unmet_for_task(conn, str(task_id))
    if waiting:
        return refuse(DEPENDENCY, "waiting on " + "; ".join(waiting))
    for name, reason, check in _registered_checks():
        try:
            detail = check(conn, member)
        except Exception as exc:
            _log.warning("run admission check %s failed for %s", name, task_id, exc_info=True)
            detail = f"{name} check failed: {exc}"
        if detail:
            return refuse(reason, str(detail))
    writers = _writers(conn, run_id, exclude=str(task_id))
    if writers:
        mine = _scope(member["scope"])
        for writer in writers:
            theirs = _scope(writer["scope"])
            if not mine:
                return refuse(SCOPE_OVERLAP, f"unscoped issue {issue_id} runs alone; {writer['issue_id']} is running")
            if not theirs:
                return refuse(SCOPE_OVERLAP, f"unscoped issue {writer['issue_id']} is running alone")
            if scopes_overlap(mine, theirs):
                return refuse(SCOPE_OVERLAP, f"scope overlaps running issue {writer['issue_id']}")
    width = width_limit(member["terms"])
    if width is not None and len(writers) >= width:
        return refuse(LANE_CAP, f"run width limit {width} reached ({len(writers)} writers)")
    limit = _capacity_refusal(conn, str(task_id), capacity or current_capacity())
    if limit is not None:
        return refuse(*limit)
    return None


def admit_claim(conn: sqlite3.Connection, task_id: str, *, lane: str = "ready") -> Optional[Refusal]:
    """:func:`check_claim` for a claim path, inside the claim's write transaction. A refusal
    leaves a ``claim_rejected`` event on the card, once per reason, not once per tick."""
    refusal = check_claim(conn, task_id)
    if refusal is None:
        return None
    from hermes_cli import kanban_db as kb
    last = conn.execute(
        "SELECT kind, payload FROM task_events WHERE task_id = ? ORDER BY id DESC LIMIT 1", (task_id,),
    ).fetchone()
    payload = {"reason": "admission", "admission": refusal.reason, "detail": refusal.detail,
               "run_id": refusal.run_id, "lane": lane}
    if last is None or last["kind"] != "claim_rejected" or (
        kb._json_dict(last["payload"]).get("admission") != refusal.reason
    ):
        kb._append_event(conn, task_id, "claim_rejected", payload)
    return refusal


def record_admission(conn: sqlite3.Connection, task_id: str, attempt: int, *, lane: str = "ready") -> None:
    """After a run card's claim won: a ``card_admitted`` run event with the writer count."""
    member = _member(conn, task_id)
    if member is None:
        return
    from hermes_cli import kanban_epic_runs as runs
    from hermes_cli.kanban_run_cards import card_attempt
    writers = len(_writers(conn, member["run_id"]))
    runs._insert_event(conn, member["run_id"], ADMITTED_EVENT, {
        "task_id": str(task_id), "issue_id": member["issue_id"], "lane": lane,
        "attempt": int(attempt), "card_attempt": card_attempt(conn, str(task_id), int(attempt)),
        "writers": writers,
    })


# --------------------------------------------------------------------------
# Status data (bead 5.1 presents it)
# --------------------------------------------------------------------------

def peak_overlap(conn: sqlite3.Connection, run_id: str) -> int:
    """Most writers observed at once in the run (from ``card_admitted`` events)."""
    peak = 0
    for row in conn.execute("SELECT payload FROM epic_run_events WHERE run_id = ? AND kind = ?",
                            (run_id, ADMITTED_EVENT)):
        try:
            peak = max(peak, int(json.loads(row["payload"] or "{}").get("writers") or 0))
        except (TypeError, ValueError, AttributeError):
            continue
    return peak


def _waiting_cards(conn: sqlite3.Connection, run_id: str) -> list[sqlite3.Row]:
    """The run's unclaimed cards that could run next, in dispatch order. A stamped run handoff in
    review is the runner's (verification and integration), not a card waiting for a worker
    (hermes-agent-dkt.54)."""
    from hermes_cli import kanban_db_dispatch as kbd
    from hermes_cli.kanban_run_handoff import stamped_task_ids
    lanes = ["ready", "review"] if kbd.review_dispatch_enabled() else ["ready"]
    stamped = stamped_task_ids(conn)
    return [row for row in conn.execute(
        "SELECT t.id AS task_id, t.status AS status, t.assignee AS assignee, r.issue_id AS issue_id "
        "FROM epic_run_requirements r JOIN tasks t ON t.id = r.task_id "
        f"WHERE r.run_id = ? AND t.claim_lock IS NULL AND t.status IN ({','.join('?' * len(lanes))}) "
        "ORDER BY CASE t.status WHEN 'ready' THEN 0 ELSE 1 END, t.priority DESC, t.created_at ASC",
        (run_id, *lanes),
    ).fetchall() if row["task_id"] not in stamped]


def _dispatcher_gate(conn: sqlite3.Connection, card: sqlite3.Row, memory_pressure: Optional[str]) -> Optional[tuple[str, str]]:
    """Why the dispatcher would hold an admissible card before trying to claim it."""
    from hermes_cli import kanban_db_dispatch as kbd
    if memory_pressure in ("critical", "elevated"):
        return MEMORY_PRESSURE, f"host memory pressure is {memory_pressure}; new workers are held back"
    if not card["assignee"]:
        return UNASSIGNED, f"card {card['task_id']} has no assignee"
    profile_exists = kbd._profile_exists_fn()
    if profile_exists is not None and not profile_exists(card["assignee"]):
        return NONSPAWNABLE, f"assignee {card['assignee']} is not a profile this host can spawn"
    lane = "review" if card["status"] == "review" else "ready"
    guard = kbd.check_respawn_guard(conn, card["task_id"], lane=lane)
    if guard is not None:
        return COOLDOWN, f"respawn guard: {guard}"
    return None


def waiting_reason(
    conn: sqlite3.Connection, card: sqlite3.Row, *, capacity: Optional[Capacity] = None,
    memory_pressure: Optional[str] = None,
) -> tuple[str, str]:
    """``(reason, detail)`` an unclaimed ready (or review-lane) run card waits on: the admission
    check's refusal, else the dispatcher's gate, else :data:`NO_REASON`. ``card`` has ``task_id``,
    ``status`` and ``assignee``. Read-only."""
    refusal = check_claim(conn, card["task_id"], capacity=capacity)
    if refusal is not None:
        return refusal.reason, refusal.detail
    gate = _dispatcher_gate(conn, card, memory_pressure)
    return gate if gate else (NO_REASON, "a lane is free and nothing holds this issue back")


def parallelism_status(
    conn: sqlite3.Connection, run_id: str, *, capacity: Optional[Capacity] = None,
    memory_pressure: Optional[str] = None,
) -> dict[str, Any]:
    """What limits the run's parallelism, as data: the current writers (each with the route its
    attempt runs on), the actual reason the next issue waits, the width limit and the peak
    observed overlap. ``fault`` is True when a lane is free, work is ready and nothing names a
    reason. Read-only."""
    from hermes_cli import kanban_epic_runs as runs
    run = runs.get_run(conn, run_id)
    if run is None:
        raise ValueError(f"no such run {run_id}")
    writers = _writers(conn, run_id)
    width = width_limit(run["terms"])
    from hermes_cli.kanban_epic_run_routes import attempt_route
    from hermes_cli.kanban_run_cards import card_attempt
    status: dict[str, Any] = {
        "run_id": run_id,
        "run_status": run["status"],
        "writers": [{"issue_id": w["issue_id"], "task_id": w["task_id"], "assignee": w["assignee"],
                     "started_at": w["started_at"], "attempt": w["attempt"],
                     "card_attempt": card_attempt(conn, w["task_id"], w["attempt"]),
                     "route": attempt_route(conn, w["attempt"])} for w in writers],
        "width_limit": width,
        "next_waiting": None,
        "peak_overlap": peak_overlap(conn, run_id),
        "fault": False,
    }
    waiting = _waiting_cards(conn, run_id)
    if waiting:
        card = waiting[0]
        reason, detail = waiting_reason(conn, card, capacity=capacity, memory_pressure=memory_pressure)
        status["next_waiting"] = {"issue_id": card["issue_id"], "task_id": card["task_id"],
                                  "reason": reason, "detail": detail}
        status["fault"] = reason == NO_REASON
        return status
    held = conn.execute(
        "SELECT t.id AS task_id, r.issue_id AS issue_id FROM epic_run_requirements r "
        "JOIN tasks t ON t.id = r.task_id WHERE r.run_id = ? AND t.status = 'todo' "
        "ORDER BY t.priority DESC, t.created_at ASC LIMIT 1", (run_id,),
    ).fetchone()
    if held is not None:
        status["next_waiting"] = {"issue_id": held["issue_id"], "task_id": held["task_id"], "reason": DEPENDENCY,
                                  "detail": dependency_detail(conn, held["task_id"])}
    return status


def dependency_detail(conn: sqlite3.Connection, task_id: str) -> str:
    """What a ``todo`` run card waits on: its open parents, else its unintegrated prerequisites."""
    from hermes_cli import kanban_db as kb
    from hermes_cli.kanban_run_release import unmet_for_task
    parents = ", ".join(f"{pid} ({st})" for pid, st in kb.unsatisfied_parents(conn, task_id))
    unintegrated = "; ".join(unmet_for_task(conn, task_id))
    return f"waiting on {parents or unintegrated}" if parents or unintegrated else "waiting on a dependency"


def log_parallelism_faults(
    conn: sqlite3.Connection, *, capacity: Optional[Capacity] = None, memory_pressure: Optional[str] = None,
) -> list[str]:
    """After a dispatcher tick: log a fault for every active run that leaves a lane free with
    ready work and no reason. Written once per waiting card until it is admitted. Returns the
    faulted run IDs."""
    from hermes_cli import kanban_epic_runs as runs
    from hermes_cli.kanban_db_connect import write_txn
    try:
        run_ids = [r[0] for r in conn.execute(
            "SELECT id FROM epic_runs WHERE status = 'active' AND ended_at IS NULL ORDER BY id")]
    except sqlite3.OperationalError:
        return []
    faulted = []
    for run_id in run_ids:
        status = parallelism_status(conn, run_id, capacity=capacity, memory_pressure=memory_pressure)
        if not status["fault"]:
            continue
        faulted.append(run_id)
        waiting = status["next_waiting"]
        with write_txn(conn):
            last = conn.execute(
                "SELECT kind, payload FROM epic_run_events WHERE run_id = ? AND kind IN (?, ?) "
                "ORDER BY id DESC LIMIT 1", (run_id, FAULT_EVENT, ADMITTED_EVENT),
            ).fetchone()
            if last is not None and last["kind"] == FAULT_EVENT and (
                json.loads(last["payload"] or "{}").get("task_id") == waiting["task_id"]
            ):
                continue
            runs._insert_event(conn, run_id, FAULT_EVENT, {
                "task_id": waiting["task_id"], "issue_id": waiting["issue_id"],
                "writers": len(status["writers"]), "width_limit": status["width_limit"],
            })
        _log.warning("epic run %s: a lane is free and ready issue %s waits with no reason",
                     run_id, waiting["issue_id"])
    return faulted
