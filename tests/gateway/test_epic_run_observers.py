"""Settle observations through the real executor (hermes-agent-dkt.11).

Acceptance:
* with staging still showing the old revision on the first recovery tick,
  the deploy stays pending and is not repeated;
* after a lost acknowledgement, a later observation records success.

The observers here are fakes; the real staging, git and Beads observers come
in later beads.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from gateway.epic_run_executor import (
    ActionKindRegistry,
    ActionOutcome,
    EpicRunExecutor,
    Observation,
    ObserverRegistry,
)
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_epic_runs as runs


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


@pytest.fixture
def conn(kanban_home):
    c = kbc.connect()
    try:
        yield c
    finally:
        c.close()


@pytest.fixture
def phases():
    saved_phases = dict(runs._PHASES)
    saved_rules = dict(runs._ACTION_RULES)
    try:
        yield runs.register_run_phase
    finally:
        runs._PHASES.clear()
        runs._PHASES.update(saved_phases)
        runs._ACTION_RULES.clear()
        runs._ACTION_RULES.update(saved_rules)


@pytest.fixture
def no_backoff(monkeypatch):
    monkeypatch.setattr(runs, "OBSERVE_RETRY_SECONDS", 0)


@pytest.fixture
def executors():
    made: list[EpicRunExecutor] = []

    def _make(registry, observers, **kwargs):
        ex = EpicRunExecutor(lambda: [kb.DEFAULT_BOARD], registry=registry, observers=observers, **kwargs)
        made.append(ex)
        return ex

    try:
        yield _make
    finally:
        for ex in made:
            ex.shutdown(wait=False)


class FakeStaging:
    """Answers deploy observations from a revision the test controls."""

    def __init__(self, revision: str):
        self.revision = revision
        self.seen: list = []

    def __call__(self, target):
        self.seen.append(target)
        want = target.inputs["sha"]
        if self.revision == want:
            return Observation("succeeded", {"revision": self.revision}, reason=f"staging runs {want}")
        return Observation("pending", {"revision": self.revision}, reason=f"staging still at {self.revision}")


def _deploys(conn, run_id):
    return [a for a in runs.list_actions(conn, run_id) if a["kind"] == "deploy"]


def _cycle(executor, conn):
    """One executor poll, then one run-step tick."""
    started = executor.poll_once()
    assert executor.wait_idle(timeout=10)
    kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: 1)
    return started


def test_staging_on_the_old_revision_at_recovery_keeps_the_deploy_pending(
    conn, phases, executors, no_backoff,
):
    run_id = runs.create_run(conn, epic_id="bd-1", base_sha="h1")
    phases("deploy", lambda ctx: ctx.reserve("deploy", inputs={"sha": "c1"}))
    (deploy_id,) = runs.run_step(conn).reserved
    runs.claim_actions(conn, executor_id="exec-dead")   # the gateway died mid-deploy
    deploy_key = _deploys(conn, run_id)[0]["action_key"]

    calls: list[str] = []
    registry = ActionKindRegistry()
    registry.register("deploy", lambda a: (calls.append(a.operation_id), ActionOutcome("succeeded"))[1])
    observers = ObserverRegistry()
    staging = FakeStaging("h0")
    observers.register("deploy", staging)
    executor = executors(registry, observers)

    # First recovery tick: the deploy is held unknown and observed once.
    result = kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: 1, epic_run_startup=True).epic_run_step
    assert result.unknown == [deploy_id]
    started = _cycle(executor, conn)
    assert [a.kind for a in started] == ["observe"]
    (target,) = staging.seen
    assert (target.id, target.kind, target.operation_id) == (
        deploy_id, "deploy", runs.operation_id(run_id, deploy_key),
    )
    assert _deploys(conn, run_id)[0]["status"] == "unknown"

    # Later ticks keep observing; the deploy itself never runs again.
    for _ in range(3):
        assert [a.kind for a in _cycle(executor, conn)] == ["observe"]
    assert calls == []
    (deploy,) = _deploys(conn, run_id)
    assert (deploy["id"], deploy["status"], deploy["attempts"]) == (deploy_id, "unknown", 1)
    assert deploy["action_key"] == deploy_key
    assert {t.operation_id for t in staging.seen} == {runs.operation_id(run_id, deploy_key)}


def test_after_a_lost_acknowledgement_a_later_observation_records_success(
    conn, phases, executors, no_backoff,
):
    run_id = runs.create_run(conn, epic_id="bd-1", base_sha="h1")
    phases("deploy", lambda ctx: ctx.reserve("deploy", inputs={"sha": "c1"}))
    applied: list[dict] = []
    runs.register_action_rules("deploy", on_accept=lambda ctx, a: applied.append(runs.action_result(a)))
    runs.run_step(conn)

    calls: list[str] = []
    staging = FakeStaging("h0")

    def _deploy(action):
        calls.append(action.operation_id)   # staging accepts it, but has not switched yet
        return ActionOutcome("unknown", reason="acknowledgement lost")

    registry = ActionKindRegistry()
    registry.register("deploy", _deploy)
    observers = ObserverRegistry()
    observers.register("deploy", staging)
    executor = executors(registry, observers)

    assert [a.kind for a in _cycle(executor, conn)] == ["deploy"]
    (deploy,) = _deploys(conn, run_id)
    assert deploy["status"] == "unknown"
    _cycle(executor, conn)                         # observed: still h0
    assert _deploys(conn, run_id)[0]["status"] == "unknown"

    staging.revision = "c1"                        # the deploy lands
    _cycle(executor, conn)
    (deploy,) = _deploys(conn, run_id)
    assert (deploy["status"], deploy["outcome"]) == ("accepted", "succeeded")
    assert applied == [{"observation": {"revision": "c1"}}]
    assert len(calls) == 1                         # never repeated
    assert executor.poll_once() == []              # nothing left to observe


def test_without_an_observer_or_with_a_broken_one_the_deploy_stays_pending(
    conn, phases, executors, no_backoff,
):
    run_id = runs.create_run(conn, epic_id="bd-1", base_sha="h1")
    phases("deploy", lambda ctx: ctx.reserve("deploy", inputs={"sha": "c1"}))
    runs.run_step(conn)
    registry = ActionKindRegistry()
    registry.register("deploy", lambda a: ActionOutcome("unknown", reason="acknowledgement lost"))
    observers = ObserverRegistry()
    executor = executors(registry, observers)
    _cycle(executor, conn)
    _cycle(executor, conn)                          # no observer registered
    assert _deploys(conn, run_id)[0]["status"] == "unknown"

    def _broken(target):
        raise ConnectionError("staging unreachable")

    observers.register("deploy", _broken)
    _cycle(executor, conn)
    assert _deploys(conn, run_id)[0]["status"] == "unknown"
    reasons = [runs._loads(e["payload"]).get("reason") for e in runs.list_events(conn, run_id)
               if e["kind"] == "observation_inconclusive"]
    assert reasons[0] == "no observer for 'deploy' actions"
    assert "staging unreachable" in reasons[-1]
    assert len(_deploys(conn, run_id)) == 1


def test_observer_registry_refuses_unknown_kinds():
    with pytest.raises(ValueError):
        ObserverRegistry().register("teleport", lambda t: Observation("pending"))
