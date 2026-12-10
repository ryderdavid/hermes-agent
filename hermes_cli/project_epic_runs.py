"""The epic runs working on a project, for the Android project board (hermes-android OpenSpec change
``project-board-live-execution``, hermes-agent-7wa.3 and .4). Read-only.

``live`` lists each open run whose repository is the project's folder, and every issue's phase as
:func:`hermes_cli.kanban_run_issue_status.issue_phase` reports it, the same reader ``/epic status``
prints, so the phone and the chat always agree. ``card`` is one issue's journey: picked up, every
attempt, the handoff and its evidence, verification and its per-criterion probes, landing and the
Beads closure. A step the tables hold nothing for is ``not_reported``, never left out, so a blank
can't read as done. Model calls per attempt are not recorded anywhere structured, so neither read
reports them.
"""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
from pathlib import Path
from typing import Any, Optional

from hermes_cli.kanban_run_issue_status import (ACCEPTED, BLOCKED, DONE, DROPPED, HANDED_OFF, INTEGRATED,
                                               INTEGRATING, IN_REVIEW, PARKED, RUNNING, VERIFYING, WAITING)

PHASE_KEYS = {WAITING: "waiting", RUNNING: "running", HANDED_OFF: "handed_off", VERIFYING: "verifying",
              ACCEPTED: "accepted", INTEGRATING: "integrating", INTEGRATED: "integrated", DONE: "done",
              PARKED: "parked", BLOCKED: "blocked", DROPPED: "dropped", IN_REVIEW: "in_review"}
#: Phases a worker or the runner is moving right now: the board animates these.
LIVE_KEYS = frozenset({"running", "handed_off", "verifying", "accepted", "integrating"})
OPEN_RUN_STATUSES = ("active", "paused")
DONE_STATE, ACTIVE, PENDING, NOT_REPORTED = "done", "active", "pending", "not_reported"


def _git_common_dir(path: str) -> Optional[str]:
    try:
        out = subprocess.run(["git", "-C", path, "rev-parse", "--path-format=absolute", "--git-common-dir"],
                             capture_output=True, text=True, timeout=5, stdin=subprocess.DEVNULL, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    line = out.stdout.strip()
    return os.path.realpath(line) if out.returncode == 0 and line else None


def same_repository(repo: Optional[str], root: Path) -> bool:
    """The run's repository is the project folder, or another worktree of the same repository."""
    if not repo:
        return False
    a, b = os.path.realpath(os.path.expanduser(repo)), os.path.realpath(str(root))
    if a == b:
        return True
    if not (os.path.isdir(a) and os.path.isdir(b)):
        return False
    common = _git_common_dir(b)
    return common is not None and common == _git_common_dir(a)


def project_runs(conn: sqlite3.Connection, root: Path) -> list[sqlite3.Row]:
    try:
        rows = conn.execute(
            f"SELECT * FROM epic_runs WHERE ended_at IS NULL AND status IN ({','.join('?' * len(OPEN_RUN_STATUSES))}) "
            "ORDER BY created_at", OPEN_RUN_STATUSES).fetchall()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):
            return []
        raise
    return [r for r in rows if same_repository(r["repo"], root)]


def _cursor(conn: sqlite3.Connection) -> int:
    try:
        return int(conn.execute("SELECT COALESCE(MAX(id), 0) FROM task_events").fetchone()[0])
    except sqlite3.OperationalError:
        return 0


def _latest_run(conn: sqlite3.Connection, task_id: Optional[str]) -> Optional[sqlite3.Row]:
    if not task_id:
        return None
    return conn.execute("SELECT id, started_at, ended_at, status, outcome FROM task_runs WHERE task_id = ? "
                        "ORDER BY id DESC LIMIT 1", (task_id,)).fetchone()


def _card(conn: sqlite3.Connection, run_id: str, entry: dict[str, Any]) -> dict[str, Any]:
    from hermes_cli.kanban_epic_run_routes import attempt_route
    key = PHASE_KEYS.get(entry["phase"], "unknown")
    latest = _latest_run(conn, entry["task_id"])
    route = attempt_route(conn, latest["id"]) if latest is not None else None
    return {
        "run_id": run_id, "issue_id": entry["issue_id"], "task_id": entry["task_id"], "phase": key,
        "phase_label": entry["phase"], "detail": entry["detail"] or None, "attempt": entry["attempt"],
        "live": key in LIVE_KEYS, "needs_you": key in ("parked", "blocked"),
        "route": {"provider": route["provider"], "model": route["model"]} if route else None,
        "attempt_started_at": latest["started_at"] if latest is not None else None,
    }


def live(conn: sqlite3.Connection, root: Path) -> dict[str, Any]:
    """Open runs on the project's repository, and a card per required issue (dropped ones left out)."""
    from hermes_cli.kanban_run_issue_status import issue_phases
    out_runs, cards = [], []
    for run in project_runs(conn, root):
        entries = [e for e in issue_phases(conn, run["id"]) if e["phase"] != DROPPED]
        run_cards = [_card(conn, run["id"], e) for e in entries]
        cards.extend(run_cards)
        out_runs.append({"run_id": run["id"], "epic_id": run["epic_id"], "status": run["status"],
                         "total": len(run_cards), "done": sum(c["phase"] == "done" for c in run_cards),
                         "live": sum(c["live"] for c in run_cards),
                         "needs_you": sum(c["needs_you"] for c in run_cards)})
    return {"runs": out_runs, "cards": cards, "cursor": _cursor(conn)}


# ── one card's journey ─────────────────────────────────────────────────────────────────────


def _loads(text: Optional[str], default: Any) -> Any:
    try:
        value = json.loads(text) if text else default
    except ValueError:
        return default
    return value if isinstance(value, type(default)) else default


def _attempts(conn: sqlite3.Connection, task_id: str) -> list[dict[str, Any]]:
    from hermes_cli.kanban_epic_run_routes import attempt_route
    rows = conn.execute("SELECT id, status, outcome, started_at, ended_at, error FROM task_runs "
                        "WHERE task_id = ? ORDER BY id", (task_id,)).fetchall()
    out = []
    for n, row in enumerate(rows, start=1):
        route = attempt_route(conn, row["id"])
        out.append({"n": n, "status": row["status"], "outcome": row["outcome"], "started_at": row["started_at"],
                    "ended_at": row["ended_at"], "error": (row["error"] or "")[:300] or None,
                    "route": {"provider": route["provider"], "model": route["model"]} if route else None})
    return out


def _handoff(conn: sqlite3.Connection, task_id: str, key: str) -> dict[str, Any]:
    from hermes_cli import kanban_run_handoff as rh
    rows = rh.list_handoffs(conn, task_id=task_id)
    if not rows:
        return {"state": ACTIVE if key == "running" else PENDING}
    row = rows[-1]
    evidence = [{"criterion": str(e.get("criterion") or "")[:600], "evidence": str(e.get("evidence") or "")[:600]}
                for e in _loads(row["evidence"], []) if isinstance(e, dict)]
    return {"state": DONE_STATE, "at": row["requested_at"], "handoff_id": row["handoff_id"],
            "status": row["status"], "summary": (row["summary"] or "")[:2000] or None,
            "evidence": evidence[:40], "changed_paths": len(_loads(row["changed_paths"], []))}


def _verification(conn: sqlite3.Connection, run_id: str, handoff_id: Optional[str], key: str) -> dict[str, Any]:
    from hermes_cli.kanban_run_verify import VERIFY_KIND
    if not handoff_id:
        return {"state": PENDING}
    rows = [r for r in conn.execute("SELECT status, outcome, result, inputs FROM epic_run_actions "
                                    "WHERE run_id = ? AND kind = ? ORDER BY id", (run_id, VERIFY_KIND)).fetchall()
            if _loads(r["inputs"], {}).get("handoff_id") == handoff_id]
    if not rows:
        return {"state": ACTIVE if key == "verifying" else (NOT_REPORTED if key in ("accepted", "integrating",
                                                                                   "integrated", "done") else PENDING)}
    verdict = _loads(rows[-1]["result"], {})
    checks = [{"name": str(n)[:200], "passed": bool(ok)} for n, ok in (verdict.get("checks") or {}).items()]
    probes = [{"criterion": str(p.get("criterion") or "")[:600], "passed": p.get("passed")}
              for p in verdict.get("probes") or [] if isinstance(p, dict)]
    passed = verdict.get("passed")
    state = ACTIVE if rows[-1]["status"] in ("reserved", "running") else (DONE_STATE if passed is True else
                                                                         "failed" if passed is False else NOT_REPORTED)
    return {"state": state, "checks": checks[:40], "probes": probes[:40],
            "reason": str(verdict.get("reason") or "")[:300] or None}


def _landing(row: sqlite3.Row, key: str) -> dict[str, Any]:
    if row["integrated_sha"]:
        return {"state": DONE_STATE, "sha": row["integrated_sha"]}
    return {"state": ACTIVE if key == "integrating" else PENDING}


def _closure(conn: sqlite3.Connection, run_id: str, row: sqlite3.Row, key: str) -> dict[str, Any]:
    from hermes_cli.kanban_run_issue_status import _closed_in_beads
    if key == "done" and (row["repair_of"] or row["issue_id"]) in _closed_in_beads(conn, run_id):
        return {"state": DONE_STATE}
    if key == "done" and not row["integrated_sha"]:
        return {"state": NOT_REPORTED}
    return {"state": PENDING}


def card(conn: sqlite3.Connection, run_id: str, issue_id: str) -> dict[str, Any]:
    """One required issue's journey in a run."""
    from hermes_cli import kanban_epic_runs as runs
    from hermes_cli.kanban_run_issue_status import _closed_in_beads, issue_phase
    run = runs.get_run(conn, run_id)
    if run is None:
        raise LookupError("no such run")
    row = conn.execute("SELECT issue_id, task_id, status AS requirement, integrated_sha, repair_of "
                       "FROM epic_run_requirements WHERE run_id = ? AND issue_id = ?", (run_id, issue_id)).fetchone()
    if row is None:
        raise LookupError("no such issue in this run")
    entry = issue_phase(conn, run, row, _closed_in_beads(conn, run_id))
    summary = _card(conn, run_id, entry)
    key = summary["phase"]
    attempts = _attempts(conn, row["task_id"]) if row["task_id"] else []
    first = attempts[0] if attempts else None
    picked_up = ({"state": DONE_STATE, "at": first["started_at"], "route": first["route"],
                  "base_sha": run["base_sha"]} if first else {"state": PENDING})
    handoff = _handoff(conn, row["task_id"], key) if row["task_id"] else {"state": PENDING}
    return {**summary, "picked_up": picked_up, "attempts": attempts[-20:], "handoff": handoff,
            "verification": _verification(conn, run_id, handoff.get("handoff_id"), key),
            "landing": _landing(row, key), "closed_in_beads": _closure(conn, run_id, row, key),
            "cursor": _cursor(conn)}


__all__ = ["ACTIVE", "DONE_STATE", "LIVE_KEYS", "NOT_REPORTED", "PENDING", "PHASE_KEYS", "card", "live",
           "project_runs", "same_repository"]
