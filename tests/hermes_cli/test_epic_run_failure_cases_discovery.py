"""Acceptance 7.2: a regression under an existing criterion (hermes-agent-dkt.36).

Spec: beads-epic-runner tasks.md 7.2; requirement "Discoveries stay within the confirmed scope",
scenarios "A regression under an existing criterion" and "The process dies after filing".

The worker on issue B reports that issue A's confirmed criterion fails again. A gateway files the
Beads child and dies before recording it; the restarted gateway finds the child by its discovery
ID and files nothing new. The child sits under A's criterion, B depends on it, and no new budget
(required issue, card, term or charge) appears. Real run step, executor and ``bd`` board in a
disposable repository (the discoveries world of 3.4).
"""

from __future__ import annotations

import pytest

from gateway import epic_run_discoveries as gw_disc
from gateway.epic_run_executor import ExecutorAction
from hermes_cli import beads_discoveries as bdisc
from hermes_cli import kanban_epic_runs as runs
from hermes_cli import kanban_run_discoveries as disc
from tests.hermes_cli.epic_run_invariants import WriterGuard, assert_invariants
from tests.hermes_cli.test_epic_run_beads_claims import BD, Recorder
from tests.hermes_cli.test_kanban_run_discoveries import (  # fixtures
    Run, _execute, _executor, board, sandbox,
)

pytestmark = pytest.mark.skipif(BD is None, reason="bd is not installed")


def test_regression_under_an_existing_criterion_with_a_kill_after_filing(board, sandbox, monkeypatch):
    run = Run(board, sandbox)
    guard = WriterGuard(monkeypatch, board, run.run_id)
    hid = run.handoff(run.card_b, [{"text": "Password login fails after the session change",
                                    "criterion": f"{run.a}#c1"}])
    before = run.budget_state()
    did = disc.discovery_id(hid, f"{hid}.d1")

    runs.run_step(board)  # recorded under A's criterion, and the filing reserved
    assert disc.get_discovery(board, did)["kind"] == "criterion"
    # A gateway claimed the filing, filed the child in Beads, and died before recording it.
    [row] = runs.claim_actions(board, executor_id="exec-dead", kinds=["file"])
    action = ExecutorAction(id=row["id"], board="default", run_id=run.run_id, kind="file",
                            key=row["action_key"], expected_head=None, inputs=runs.action_inputs(row), attempt=1)
    assert gw_disc.make_handler(bd=BD, env=sandbox.env)(action).outcome == "succeeded"
    assert len(run.filed(did)) == 1

    rec = Recorder()
    executor = _executor(sandbox, runner=rec)
    try:
        step = runs.run_step(board, startup=True)
        assert row["id"] in step.unknown
        for _ in range(3):
            _execute(executor)
            runs.run_step(board)
    finally:
        executor.shutdown(wait=True)

    assert not any("create" in argv for argv in rec.calls)  # no duplicate Beads issue
    [child] = run.filed(did)
    found = disc.get_discovery(board, did)
    assert (found["status"], found["beads_id"]) == ("filed", child["id"])
    assert run.file_keys() == [disc.file_key(did, 1)]
    assert run.show(child["id"]).get("parent") == run.a  # under the criterion's issue
    deps = {d["id"]: d.get("dependency_type") for d in run.show(run.b).get("dependencies") or []}
    assert deps.get(child["id"]) == "blocks"  # the discovering issue depends on it
    assert run.budget_state() == before  # no new budget
    assert runs.list_questions(board, run.run_id) == []

    assert_invariants(board, run.run_id, guard, {run.card_a: 0, run.card_b: 0})
