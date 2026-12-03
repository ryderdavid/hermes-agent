"""Acceptance 7.2: a broken Beads setup (hermes-agent-dkt.36).

Spec: beads-epic-runner tasks.md 7.2; design Decision 3 ("Beads is healthy before work is
admitted"); requirement "A store outage stops new work, not progress".

A real ``bd`` repository initialised on a fork (contributor routing: the Beads store is read-only
for the run). The real Beads health check runs as an executor observe action and the real
admission hook refuses the run card on every tick and across a gateway restart: no attempt starts
and nothing is charged. The owner applies the offered fix, the config change triggers a recheck,
and exactly one attempt is admitted. No Beads data is moved.
"""

from __future__ import annotations

import functools
from pathlib import Path

import pytest

from gateway import epic_run_beads_health as gw_health
from gateway.epic_run_executor import ActionKindRegistry, EpicRunExecutor, ObserveTargets
from hermes_cli import beads_health as bh
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_epic_run_beads_health as health
from hermes_cli import kanban_epic_runs as runs
from hermes_cli import kanban_run_admission as adm
from hermes_cli.kanban_run_cards import create_run_card
from tests.hermes_cli.epic_run_invariants import WriterGuard, assert_invariants
from tests.hermes_cli.test_epic_run_beads_health import BD, Sandbox, _without_probe

pytestmark = pytest.mark.skipif(BD is None, reason="bd is not installed")


@pytest.fixture
def board(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for var in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_DB", "HERMES_KANBAN_RUN_ID", "HERMES_KANBAN_BOARD"):
        monkeypatch.delenv(var, raising=False)
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    # Only the real Beads health check guards admission here (claims, routes and outages are
    # other beads' concerns and would refuse for their own reasons).
    monkeypatch.setattr(adm, "_CHECKS", {})
    monkeypatch.setattr(adm, "_DEFAULT_CHECKS_INSTALLED", True)
    health.install_admission_check()
    saved = dict(runs._PHASES)
    conn = kbc.connect()
    try:
        yield conn
    finally:
        conn.close()
        runs._PHASES.clear()
        runs._PHASES.update(saved)


def _tick(conn, ex, *, startup=False):
    runs.run_step(conn, startup=startup)
    ex.poll_once()
    assert ex.wait_idle(timeout=180)
    runs.run_step(conn)


def test_broken_beads_setup_admits_nothing_until_fixed(board, tmp_path, monkeypatch):
    sandbox = Sandbox(tmp_path / "bd")
    repo = sandbox.make_repo("brk", upstream=True)  # fork init: contributor routing
    epic = sandbox.create(repo, "the epic", "--type", "epic", "--repo", ".")
    issue = sandbox.create(repo, "the issue", "--repo", ".")
    rows_before = sandbox.snapshot(repo)

    registry, targets = ActionKindRegistry(), ObserveTargets()
    gw_health.install(registry=registry, targets=targets,
                      check=functools.partial(bh.check_beads_health, bd=BD, env=sandbox.env))
    ex = EpicRunExecutor(lambda: [kb.DEFAULT_BOARD], registry=registry)
    try:
        run_id = runs.create_run(board, epic_id=epic, repo=str(repo),
                                 terms={"beads": {"repo_path": str(repo), "beads_dir": str(repo / ".beads")}})
        with kb.write_txn(board):
            board.execute("INSERT INTO epic_run_requirements (run_id, issue_id, created_at, updated_at) "
                          "VALUES (?, ?, 0, 0)", (run_id, issue))
        card = create_run_card(board, run_id=run_id, issue_id=issue, title=issue, assignee="worker")
        guard = WriterGuard(monkeypatch, board, run_id)
        health.request_beads_health(board, run_id, "confirmation")
        _tick(board, ex)

        status = health.beads_health_status(board, run_id)
        assert status["state"] == "unhealthy" and [f["id"] for f in status["fixes"]] == ["clear_contributor_routing"]
        for startup in (False, False, True):  # ordinary ticks and a gateway restart (recovery recheck)
            refusal = adm.check_claim(board, card)
            assert refusal is not None and refusal.reason == adm.BEADS_UNAVAILABLE
            assert kb.claim_task(board, card) is None
            _tick(board, ex, startup=startup)
        assert "read-only" in health.beads_admission_refusal(board, run_id)
        assert board.execute("SELECT COUNT(*) FROM task_runs WHERE task_id = ?", (card,)).fetchone()[0] == 0
        assert guard.claims == []

        # The owner applies the offered fix; the config change rechecks, and the card is admitted once.
        fix = health.beads_health_status(board, run_id)["fixes"][0]
        done = bh.apply_fix(next(f for f in sandbox.check(repo, epic_id=epic).fixes if f.id == fix["id"]),
                            env=sandbox.env)
        assert all(d["ok"] for d in done), done
        assert health.note_beads_config_change(board, repo=str(repo))
        _tick(board, ex)
        assert health.beads_health_status(board, run_id)["state"] == "healthy"
        assert adm.check_claim(board, card) is None
        assert kb.claim_task(board, card) is not None
        assert kb.claim_task(board, card) is None  # one writer
        assert len(guard.claims) == 1

        assert _without_probe(sandbox.snapshot(repo)) == rows_before  # no Beads issue moved or duplicated
        assert_invariants(board, run_id, guard, {card: 0})
    finally:
        ex.shutdown(wait=False)
