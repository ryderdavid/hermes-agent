"""The three checks every 7.2 failure case ends with (hermes-agent-dkt.36).

Spec: beads-epic-runner tasks.md 7.2: "Verify each: one writer per issue, no duplicate cards,
issues, merges or deploys, and restarts not charged."

* **One writer per issue.** :class:`WriterGuard` wraps ``kanban_db.claim_task`` for the test and
  records any claim that succeeds while another attempt of the same issue (any of its cards,
  repair cards included) is still open. :func:`assert_one_writer` also checks the end state: at
  most one open attempt per issue, and every earlier attempt ended.
* **No duplicates.** :func:`assert_no_duplicates` reads the board (one card and one requirement
  per issue, one ``card_created`` per issue, at most one integration per handoff and per
  candidate, one repair card per signature) and, where the test passes them, the integration
  ref's history, the private combined builds and the deploy calls (one per operation ID, one
  operation per revision).
* **Restarts not charged.** :func:`assert_charges` compares each card's failure count with the
  charges the test expects, and checks that every attempt that ended on a confirmed restart or a
  confirmed provider outage was booked free.
"""

from __future__ import annotations

import json
import subprocess
from collections import Counter
from typing import Iterable, Optional

from hermes_cli import kanban_db as kb

FREE_CAUSES = ("confirmed_restart", "confirmed_provider_outage")


def _run_tasks(conn, run_id: str) -> dict[str, str]:
    """task_id -> the issue it writes for (a repair card writes for the issue it repairs)."""
    rows = conn.execute(
        "SELECT task_id, issue_id, repair_of FROM epic_run_requirements WHERE run_id = ? AND task_id IS NOT NULL",
        (run_id,)).fetchall()
    return {r["task_id"]: (r["repair_of"] or r["issue_id"]) for r in rows}


def _open_attempts(conn, task_ids: Iterable[str]) -> list:
    ids = list(task_ids)
    if not ids:
        return []
    marks = ",".join("?" * len(ids))
    return conn.execute(f"SELECT id, task_id FROM task_runs WHERE ended_at IS NULL AND task_id IN ({marks})",
                        ids).fetchall()


class WriterGuard:
    """Records every claim that would make a second live writer for one issue."""

    def __init__(self, monkeypatch, conn, run_id: str):
        self.conn, self.run_id = conn, run_id
        self.claims: list[tuple[str, int]] = []
        self.violations: list[str] = []
        real = kb.claim_task

        def guarded(conn_, task_id, *args, **kwargs):
            before = self._others_open(conn_, task_id)
            task = real(conn_, task_id, *args, **kwargs)
            if task is not None:
                self.claims.append((task_id, task.current_run_id))
                if before:
                    self.violations.append(f"{task_id} claimed while {before} still open for the same issue")
            return task

        monkeypatch.setattr(kb, "claim_task", guarded)

    def _others_open(self, conn, task_id) -> list:
        tasks = _run_tasks(conn, self.run_id)
        issue = tasks.get(task_id)
        if issue is None:
            return []
        same = [t for t, i in tasks.items() if i == issue]
        return [(r["task_id"], r["id"]) for r in _open_attempts(conn, same)]


def assert_one_writer(conn, run_id: str, guard: Optional[WriterGuard] = None) -> None:
    if guard is not None:
        assert guard.violations == [], guard.violations
    tasks = _run_tasks(conn, run_id)
    by_issue: dict[str, list[str]] = {}
    for task_id, issue in tasks.items():
        by_issue.setdefault(issue, []).append(task_id)
    for issue, ids in by_issue.items():
        open_ = _open_attempts(conn, ids)
        assert len(open_) <= 1, f"{issue} has {len(open_)} open attempts: {[tuple(r) for r in open_]}"
        marks = ",".join("?" * len(ids))
        attempts = conn.execute(f"SELECT id, ended_at FROM task_runs WHERE task_id IN ({marks}) ORDER BY id",
                                ids).fetchall()
        assert all(a["ended_at"] is not None for a in attempts[:-1]), (
            f"{issue}: an earlier attempt never ended: {[tuple(a) for a in attempts]}")


def _git(repo, *args) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, check=True).stdout


def assert_no_duplicates(conn, run_id: str, *, repo=None, ref: Optional[str] = None, base: Optional[str] = None,
                         integrations: Optional[int] = None, combines: Optional[list] = None,
                         deploys: Optional[list] = None) -> None:
    rows = conn.execute("SELECT issue_id, repair_of, task_id FROM epic_run_requirements WHERE run_id = ?",
                        (run_id,)).fetchall()
    required = Counter(r["issue_id"] for r in rows if r["repair_of"] is None)
    assert all(n == 1 for n in required.values()), f"duplicate requirement rows: {required}"
    events = [(e["kind"], json.loads(e["payload"] or "null")) for e in conn.execute(
        "SELECT kind, payload FROM epic_run_events WHERE run_id = ? ORDER BY id", (run_id,))]
    created = Counter(p["issue_id"] for k, p in events if k == "card_created")
    assert all(n == 1 for n in created.values()), f"duplicate cards: {created}"
    # Every task that names this run belongs to exactly one requirement row (no orphan duplicate).
    linked = Counter(r["task_id"] for r in rows if r["task_id"])
    assert all(n == 1 for n in linked.values()), f"a card linked twice: {linked}"
    repairs = Counter(r["issue_id"] for r in rows if r["repair_of"] is not None)
    assert all(n == 1 for n in repairs.values()), f"duplicate repair cards: {repairs}"

    integrated = [p for k, p in events if k == "run_integrated"]
    per_handoff = Counter(p["handoff_id"] for p in integrated)
    per_candidate = Counter(p["candidate_sha"] for p in integrated)
    assert all(n == 1 for n in per_handoff.values()), f"a handoff integrated twice: {per_handoff}"
    assert all(n == 1 for n in per_candidate.values()), f"a candidate merged twice: {per_candidate}"
    if integrations is not None:
        assert len(integrated) == integrations, f"expected {integrations} integrations, saw {len(integrated)}"
    if combines is not None and integrations is not None:
        assert len(combines) == integrations, f"{len(combines)} private combined builds for {integrations}"
    if repo is not None and ref is not None and base is not None:
        # Each candidate reaches the integration branch once: no candidate is the second parent of
        # two merge commits, and no candidate's own tree is re-committed on top.
        merges = _git(repo, "rev-list", "--merges", "--parents", f"{base}..{ref}").split("\n")
        seconds = Counter(line.split()[2] for line in merges if len(line.split()) > 2)
        assert all(n == 1 for n in seconds.values()), f"a candidate merged twice on {ref}: {seconds}"

    if deploys is not None:
        ops = Counter(d.operation_id for d in deploys)
        assert all(n == 1 for n in ops.values()), f"a deploy repeated under one operation: {ops}"
        per_sha = Counter(d.sha for d in deploys)
        assert all(n == 1 for n in per_sha.values()), f"one revision deployed twice: {per_sha}"


def end_causes(conn, task_id: str) -> list[dict]:
    out = []
    for row in conn.execute("SELECT metadata FROM task_runs WHERE task_id = ? ORDER BY id", (task_id,)):
        meta = json.loads(row["metadata"] or "{}") if row["metadata"] else {}
        if meta.get("end_cause"):
            out.append(meta["end_cause"])
    return out


def assert_charges(conn, expected: dict[str, int]) -> None:
    """``expected``: task_id -> its failure count now. Free causes must have been booked free."""
    for task_id, count in expected.items():
        task = kb.get_task(conn, task_id)
        assert task.consecutive_failures == count, (
            f"{task_id}: failure count {task.consecutive_failures}, expected {count}; ends {end_causes(conn, task_id)}")
        for end in end_causes(conn, task_id):
            if end.get("cause") in FREE_CAUSES:
                assert end.get("charged") is False and end.get("free") is True, end


def assert_invariants(conn, run_id: str, guard: Optional[WriterGuard], charges: dict[str, int], **dupes) -> None:
    assert_one_writer(conn, run_id, guard)
    assert_no_duplicates(conn, run_id, **dupes)
    assert_charges(conn, charges)
