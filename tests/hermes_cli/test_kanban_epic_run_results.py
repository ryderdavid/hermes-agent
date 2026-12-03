"""Result matching and pending ambiguous outcomes (hermes-agent-dkt.11).

Spec: beads-epic-runner, design Decision 1; requirement "Action results are
accepted only when they still match". These tests play the executor by hand;
tests/gateway/test_epic_run_observers.py drives the real executor.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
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


T0 = 1_000_000


def _action(conn, action_id):
    return conn.execute("SELECT * FROM epic_run_actions WHERE id = ?", (action_id,)).fetchone()


def _event_kinds(conn, run_id) -> list[str]:
    return [e["kind"] for e in runs.list_events(conn, run_id)]


def _observes(conn, run_id) -> list:
    return [a for a in runs.list_actions(conn, run_id) if a["kind"] == "observe"]


def _unknown_deploy(conn, phases, *, run_status="active"):
    """A run whose deploy lost its acknowledgement; returns (run, deploy id)."""
    run_id = runs.create_run(conn, epic_id="bd-1", base_sha="h1")
    phases("deploy", lambda ctx: ctx.reserve("deploy", inputs={"sha": "c1", "target": "staging"}))
    (deploy_id,) = runs.run_step(conn, now=T0).reserved
    runs.unregister_run_phase("deploy")
    assert [a["id"] for a in runs.claim_actions(conn)] == [deploy_id]
    if run_status != "active":
        runs.set_run_status(conn, run_id, run_status)
    runs.record_action_result(conn, deploy_id, outcome="unknown", reason="acknowledgement lost")
    return run_id, deploy_id


def _observe(conn, *, verdict=None, observed=None, outcome="succeeded", reason=None):
    """Play the executor for every claimable settle observation."""
    claimed = runs.claim_actions(conn, kinds=(), settle_observations=True)
    for row in claimed:
        result = {} if verdict is None else {"verdict": verdict, "observed": observed or {}}
        assert runs.record_action_result(conn, row["id"], outcome=outcome, result=result, reason=reason)
    return claimed


def test_an_unknown_action_gets_one_observation_that_names_it(conn, phases):
    run_id, deploy_id = _unknown_deploy(conn, phases)
    result = runs.run_step(conn, now=T0)
    assert result.unknown == [deploy_id]
    (obs,) = _observes(conn, run_id)
    assert result.reserved == [obs["id"]]
    assert obs["action_key"] == runs.settle_observe_key(deploy_id, 1)
    assert obs["expected_head"] is None          # an observation is never stale itself
    deploy = _action(conn, deploy_id)
    assert runs.action_inputs(obs) == {
        "settles": deploy_id, "kind": "deploy", "action_key": deploy["action_key"],
        "operation_id": runs.operation_id(run_id, deploy["action_key"]),
        "expected_head": "h1", "inputs": {"sha": "c1", "target": "staging"}, "round": 1,
    }
    # Outstanding observation: later ticks reserve nothing more.
    for t in (T0 + 1, T0 + 10_000):
        assert runs.run_step(conn, now=t).reserved == []
    # Plain claims never pick it up; only an executor that observes does.
    assert runs.claim_actions(conn) == []
    assert [r["id"] for r in runs.claim_actions(conn, kinds=(), settle_observations=True)] == [obs["id"]]


def test_a_pending_observation_keeps_the_deploy_pending_and_never_repeats_it(conn, phases):
    run_id, deploy_id = _unknown_deploy(conn, phases)
    runs.run_step(conn, now=T0)
    _observe(conn, verdict="pending", observed={"revision": "h0"}, reason="staging still at h0")
    result = runs.run_step(conn, now=T0 + 1)
    deploy = _action(conn, deploy_id)
    assert (deploy["status"], deploy["outcome"], deploy["attempts"]) == ("unknown", "unknown", 1)
    assert "observation_inconclusive" in _event_kinds(conn, run_id)
    assert result.accepted == [_observes(conn, run_id)[0]["id"]]  # the read itself is recorded
    assert result.reserved == []                                   # backing off

    # The next round waits OBSERVE_RETRY_SECONDS, then doubles.
    assert runs.run_step(conn, now=T0 + runs.OBSERVE_RETRY_SECONDS).reserved == []
    (second,) = runs.run_step(conn, now=T0 + 1 + runs.OBSERVE_RETRY_SECONDS).reserved
    assert _action(conn, second)["action_key"] == runs.settle_observe_key(deploy_id, 2)
    _observe(conn, verdict="pending")
    t2 = T0 + 2 + runs.OBSERVE_RETRY_SECONDS
    runs.run_step(conn, now=t2)
    assert runs.run_step(conn, now=t2 + 2 * runs.OBSERVE_RETRY_SECONDS - 1).reserved == []
    assert len(runs.run_step(conn, now=t2 + 2 * runs.OBSERVE_RETRY_SECONDS).reserved) == 1

    # The deploy itself was never re-reserved, re-claimed or re-keyed.
    deploys = [a for a in runs.list_actions(conn, run_id) if a["kind"] == "deploy"]
    assert [(a["id"], a["status"], a["attempts"]) for a in deploys] == [(deploy_id, "unknown", 1)]
    assert runs.claim_actions(conn, kinds=("deploy",)) == []


def test_after_a_lost_acknowledgement_a_later_observation_records_success(conn, phases):
    run_id, deploy_id = _unknown_deploy(conn, phases)
    applied: list[dict] = []
    runs.register_action_rules(
        "deploy", on_accept=lambda ctx, a: applied.append((a["outcome"], runs.action_result(a))),
    )
    runs.run_step(conn, now=T0)
    _observe(conn, verdict="pending", observed={"revision": "h0"})
    runs.run_step(conn, now=T0)
    runs.run_step(conn, now=T0 + runs.OBSERVE_RETRY_SECONDS)
    _observe(conn, verdict="succeeded", observed={"revision": "c1"}, reason="staging runs c1")
    result = runs.run_step(conn, now=T0 + runs.OBSERVE_RETRY_SECONDS)
    assert deploy_id in result.accepted
    deploy = _action(conn, deploy_id)
    assert (deploy["status"], deploy["outcome"], deploy["reason"]) == (
        "accepted", "succeeded", "staging runs c1",
    )
    assert runs.action_result(deploy) == {"observation": {"revision": "c1"}}
    assert applied == [("succeeded", {"observation": {"revision": "c1"}})]
    assert "action_settled" in _event_kinds(conn, run_id)
    assert deploy["attempts"] == 1
    # Settled: no further observation is reserved.
    assert runs.run_step(conn, now=T0 + 100_000).reserved == []


def test_an_observation_can_record_that_the_effect_did_not_happen(conn, phases):
    run_id, deploy_id = _unknown_deploy(conn, phases)
    runs.run_step(conn, now=T0)
    _observe(conn, verdict="failed", observed={"operation": "rejected"})
    runs.run_step(conn, now=T0)
    deploy = _action(conn, deploy_id)
    assert (deploy["status"], deploy["outcome"]) == ("accepted", "failed")
    assert run_id


def test_an_observation_that_could_not_be_read_settles_nothing(conn, phases):
    run_id, deploy_id = _unknown_deploy(conn, phases)
    runs.run_step(conn, now=T0)
    (obs,) = _observe(conn, outcome="unknown", reason="handler raised: staging unreachable")
    runs.run_step(conn, now=T0)
    assert _action(conn, deploy_id)["status"] == "unknown"
    # The failed read is recorded, not itself held as a new unknown to observe.
    assert _action(conn, obs["id"])["status"] == "accepted"
    assert [a["action_key"] for a in _observes(conn, run_id)] == [runs.settle_observe_key(deploy_id, 1)]
    # A succeeded read that carries no verdict settles nothing either.
    (second,) = runs.run_step(conn, now=T0 + runs.OBSERVE_RETRY_SECONDS).reserved
    _observe(conn)
    runs.run_step(conn, now=T0 + runs.OBSERVE_RETRY_SECONDS)
    assert _action(conn, deploy_id)["status"] == "unknown"
    assert _action(conn, second)["status"] == "accepted"


def test_a_settled_result_for_a_moved_head_is_discarded_with_the_reason(conn, phases):
    run_id, deploy_id = _unknown_deploy(conn, phases)
    runs.run_step(conn, now=T0)
    runs.set_expected_head(conn, run_id, "h2")  # integration moved on meanwhile
    applied: list[int] = []
    runs.register_action_rules("deploy", on_accept=lambda ctx, a: applied.append(a["id"]))
    _observe(conn, verdict="succeeded", observed={"revision": "c1"})
    result = runs.run_step(conn, now=T0)
    assert result.rejected == [deploy_id]
    deploy = _action(conn, deploy_id)
    assert deploy["status"] == "rejected"
    assert "h1" in deploy["reason"] and "h2" in deploy["reason"]
    assert deploy["outcome"] == "succeeded"   # the real effect stays recorded
    assert runs.action_result(deploy)["observation"] == {"revision": "c1"}
    assert applied == []
    assert "action_rejected" in _event_kinds(conn, run_id)


def test_an_unknown_effect_is_settled_while_the_run_is_paused(conn, phases):
    run_id, deploy_id = _unknown_deploy(conn, phases, run_status="paused")
    phases("more", lambda ctx: ctx.reserve("verify", inputs={"c": 1}))
    result = runs.run_step(conn, now=T0)
    (obs,) = _observes(conn, run_id)
    assert result.reserved == [obs["id"]]                 # the read, but no new work
    assert runs.claim_actions(conn) == []                 # nothing else starts while paused
    _observe(conn, verdict="succeeded", observed={"revision": "c1"})
    assert deploy_id in runs.run_step(conn, now=T0).accepted
    assert (_action(conn, deploy_id)["status"], _action(conn, deploy_id)["outcome"]) == (
        "accepted", "succeeded",
    )
    assert [a["kind"] for a in runs.list_actions(conn, run_id)] == ["deploy", "observe"]


def test_an_unknown_effect_is_settled_after_the_run_ended(conn, phases):
    run_id, deploy_id = _unknown_deploy(conn, phases)
    with kb.write_txn(conn):
        conn.execute("UPDATE epic_runs SET status = 'abandoned', ended_at = 1 WHERE id = ?", (run_id,))
    runs.run_step(conn, now=T0)
    _observe(conn, verdict="succeeded")
    runs.run_step(conn, now=T0)
    assert _action(conn, deploy_id)["outcome"] == "succeeded"


def test_observations_ignore_an_action_already_settled(conn, phases):
    run_id, deploy_id = _unknown_deploy(conn, phases)
    runs.run_step(conn, now=T0)
    (obs,) = runs.claim_actions(conn, kinds=(), settle_observations=True)
    with kb.write_txn(conn):  # settled some other way meanwhile
        conn.execute("UPDATE epic_run_actions SET status = 'rejected' WHERE id = ?", (deploy_id,))
    runs.record_action_result(conn, obs["id"], outcome="succeeded", result={"verdict": "succeeded"})
    runs.run_step(conn, now=T0)
    assert _action(conn, deploy_id)["status"] == "rejected"
    assert "observation_ignored" in _event_kinds(conn, run_id)
