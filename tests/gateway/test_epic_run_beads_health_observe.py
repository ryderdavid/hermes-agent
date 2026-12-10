"""Beads health as an executor observe action, and the admission hook
(hermes-agent-y2n, task 2.3). The check here is a fake; the real check runs
against disposable bd repositories in
``tests/hermes_cli/test_epic_run_beads_health.py``.
"""

from __future__ import annotations

import time
from pathlib import Path

import pytest

from gateway import epic_run_beads_health as gw_health
from gateway.epic_run_executor import (
    ActionKindRegistry,
    ActionOutcome,
    EpicRunExecutor,
    ExecutorAction,
    ObserveTargets,
)
from hermes_cli import beads_health
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_epic_run_beads_health as health
from hermes_cli import kanban_epic_runs as runs


@pytest.fixture
def conn(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    c = kbc.connect()
    try:
        yield c
    finally:
        c.close()


@pytest.fixture
def phases():
    saved = dict(runs._PHASES)
    try:
        yield
    finally:
        runs._PHASES.clear()
        runs._PHASES.update(saved)


class FakeCheck:
    def __init__(self, healthy=True):
        self.healthy = healthy
        self.calls: list[dict] = []

    def __call__(self, repo, **kwargs):
        self.calls.append({"repo": repo, **kwargs})
        h = beads_health.BeadsHealth(repo=repo, epic_id=kwargs.get("epic_id"), board=f"{repo}/.beads")
        if not self.healthy:
            h.problems.append(beads_health.Problem(
                "contributor_routing", "Beads is set up for contributor routing, so the Beads store is read-only for this run.",
            ))
            h.fixes.append(beads_health.Fix("clear_contributor_routing", "clear contributor routing", "", ("role",), ()))
        h.healthy = self.healthy
        return h


@pytest.fixture
def rig(conn, phases):
    made: list[EpicRunExecutor] = []

    def _make(check):
        registry, targets = ActionKindRegistry(), ObserveTargets()
        gw_health.install(registry=registry, targets=targets, check=check)
        ex = EpicRunExecutor(lambda: [kb.DEFAULT_BOARD], registry=registry)
        made.append(ex)
        return ex

    try:
        yield _make
    finally:
        for ex in made:
            ex.shutdown(wait=False)


def _new_run(conn, status="active", repo="/repos/app", epic_id="app-1"):
    return runs.create_run(
        conn, epic_id=epic_id, repo=repo, base_sha="h1", status=status,
        terms={"beads": {"repo_path": repo, "beads_dir": f"{repo}/.beads", "fork_url": "git@x:me/app"}},
    )


def _run_checks(conn, executor):
    started = executor.poll_once()
    assert executor.wait_idle(timeout=10)
    runs.run_step(conn)
    return started


def test_check_before_confirmation_runs_as_an_observe_action(conn, rig):
    check = FakeCheck(healthy=True)
    ex = rig(check)
    run_id = _new_run(conn, status="proposed")  # not yet confirmed
    action_id = health.request_beads_health(conn, run_id, "confirmation")
    assert action_id is not None
    assert health.beads_admission_refusal(conn, run_id).startswith("Beads health is being checked")

    started = _run_checks(conn, ex)
    assert [(a.kind, a.inputs["target"], a.inputs["trigger"]) for a in started] == [
        ("observe", "beads_health", "confirmation"),
    ]
    assert check.calls == [{"repo": "/repos/app", "epic_id": "app-1",
                            "intended_board": "/repos/app/.beads", "fork_url": "git@x:me/app"}]
    assert health.beads_admission_refusal(conn, run_id) is None
    assert health.beads_health_status(conn, run_id)["state"] == "healthy"


def test_an_unhealthy_result_refuses_admission_and_offers_the_fix(conn, rig):
    ex = rig(FakeCheck(healthy=False))
    run_id = _new_run(conn)
    health.request_beads_health(conn, run_id, "confirmation")
    _run_checks(conn, ex)

    refusal = health.beads_admission_refusal(conn, run_id)
    assert refusal and "read-only" in refusal and "no run work is admitted" in refusal
    status = health.beads_health_status(conn, run_id)
    assert status["state"] == "unhealthy"
    assert [f["id"] for f in status["fixes"]] == ["clear_contributor_routing"]


def test_a_run_never_checked_is_refused(conn):
    run_id = _new_run(conn)
    assert "not been checked" in health.beads_admission_refusal(conn, run_id)


def test_recovery_checks_once_and_normal_ticks_do_not_recheck(conn, rig):
    check = FakeCheck(healthy=True)
    ex = rig(check)
    run_id = _new_run(conn)
    health.request_beads_health(conn, run_id, "confirmation")
    _run_checks(conn, ex)
    assert len(check.calls) == 1

    for _ in range(3):  # ordinary ticks: no new check
        runs.run_step(conn)
        _run_checks(conn, ex)
    assert len(check.calls) == 1

    runs.run_step(conn, startup=True)  # gateway restart
    assert health.beads_admission_refusal(conn, run_id).startswith("Beads health is being checked (recovery)")
    _run_checks(conn, ex)
    assert len(check.calls) == 2
    assert health.beads_admission_refusal(conn, run_id) is None
    events = [(e["kind"], e["payload"]) for e in runs.list_events(conn, run_id) if e["kind"] == "beads_health"]
    assert len(events) == 2


def test_a_config_change_rechecks_open_runs_of_that_repository(conn, rig):
    check = FakeCheck(healthy=True)
    ex = rig(check)
    run_a = _new_run(conn)
    run_b = _new_run(conn, repo="/repos/other", epic_id="other-1")  # one unfinished run per epic
    for r in (run_a, run_b):
        health.request_beads_health(conn, r, "confirmation")
    _run_checks(conn, ex)
    assert health.beads_admission_refusal(conn, run_a) is None

    reserved = health.note_beads_config_change(conn, repo="/repos/app")
    assert len(reserved) == 1
    assert health.beads_admission_refusal(conn, run_a)  # held until the recheck passes
    assert health.beads_admission_refusal(conn, run_b) is None

    check.healthy = False
    _run_checks(conn, ex)
    assert "read-only" in health.beads_admission_refusal(conn, run_a)


def test_an_active_run_never_checked_gets_an_initial_check(conn, rig):
    health.install()
    ex = rig(FakeCheck(healthy=True))
    run_id = _new_run(conn)
    runs.run_step(conn)
    _run_checks(conn, ex)
    assert health.beads_admission_refusal(conn, run_id) is None
    assert health.latest_check(conn, run_id)["action_key"] == "observe:beads_health:1:initial"


def test_a_moved_head_does_not_discard_a_health_result(conn, rig):
    ex = rig(FakeCheck(healthy=True))
    run_id = _new_run(conn)
    health.request_beads_health(conn, run_id, "confirmation")
    ex.poll_once()
    assert ex.wait_idle(timeout=10)
    runs.set_expected_head(conn, run_id, "h2")
    runs.run_step(conn)
    assert health.beads_admission_refusal(conn, run_id) is None


def test_a_check_that_cannot_finish_refuses_admission(conn, rig):
    def _explodes(repo, **kwargs):
        raise RuntimeError("bd vanished")

    ex = rig(_explodes)
    run_id = _new_run(conn)
    health.request_beads_health(conn, run_id, "confirmation")
    _run_checks(conn, ex)
    status = health.beads_health_status(conn, run_id)
    assert status["state"] == "error" and "could not finish" in status["message"]
    # A new check may be requested after a failed one.
    assert health.request_beads_health(conn, run_id, "config_change") is not None


def test_an_observe_action_with_an_unknown_target_fails():
    targets = ObserveTargets()
    action = ExecutorAction(id=1, board="b", run_id="r", kind="observe", key="k",
                            expected_head=None, inputs={"target": "nope"}, attempt=1)
    out = targets(action)
    assert isinstance(out, ActionOutcome) and out.outcome == "failed" and "nope" in out.reason
