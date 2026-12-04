"""Acceptance 7.2: an interruption after a write but before its acknowledgement (hermes-agent-dkt.36).

Spec: beads-epic-runner tasks.md 7.2; design Decision 1 ("An outcome that is unknown or ambiguous
stays pending until an observe action settles it"), Decision 6 (a restart after the commit but
before the stamp stamps the recorded SHA once) and Decision 8 (a restart between integration and
closeout closes the issue exactly once).

Two external writes are made by a gateway that dies before recording them: the runner's commit of
issue A's handoff, and later A's ``bd close``. Each time a fresh gateway starts, holds the action
unknown, settles it by observation, and does not write again. Issue B (which depends on A) is then
released and claimable. Real run step, executor, runner commit, verification, combined build,
``git update-ref`` and a real ``bd`` board in a disposable repository (the release world of 4.2).
"""

from __future__ import annotations

import pytest

from hermes_cli import beads_close as bcl
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_epic_runs as runs
from hermes_cli import kanban_run_handoff as handoff
from hermes_cli import kanban_run_release as rel
from tests.hermes_cli.epic_run_invariants import WriterGuard, assert_invariants
from tests.hermes_cli.test_epic_run_beads_claims import BD, Recorder
from tests.hermes_cli.test_kanban_run_integrate import FEATURE, REF
from tests.hermes_cli.test_kanban_run_release import (  # fixtures
    A, B, closes, conn, installed, kanban_home, world,
)

pytestmark = [pytest.mark.usefixtures("epic_beads_healthy"),
              pytest.mark.skipif(BD is None, reason="bd is not installed")]


def _restart(world):
    with kbc.connect_closing() as fresh:
        return runs.run_step(fresh, startup=True)


def test_interruption_after_a_write_before_its_acknowledgement(world, monkeypatch):
    guard = WriterGuard(monkeypatch, world.conn, world.run_id)
    world.tick()
    base_commits = world.commits()

    # Write 1: the runner's commit of A's handoff, made by a gateway that died before recording it.
    world.start_attempt()
    for rel_path, text in FEATURE.items():
        (world.checkout / rel_path).parent.mkdir(parents=True, exist_ok=True)
        (world.checkout / rel_path).write_text(text)
    saved = world.request()
    assert saved["ok"], saved
    runs.run_step(world.conn)  # reserves the commit
    (commit,) = runs.claim_actions(world.conn, executor_id="exec-dead", kinds=["commit"])
    outcome, result, _ = handoff.commit_handoff(runs.action_inputs(commit))
    assert outcome == "succeeded" and world.commits() == base_commits + 1
    sha = result["sha"]

    step = _restart(world)
    assert commit["id"] in step.unknown
    world.drive(2)  # observed, stamped once, verified; integrate reserved
    row = world.row(saved["handoff_id"])
    assert row["candidate_commit"] == sha and world.commits() == base_commits + 1
    assert len(world.events(handoff.STAMP_EVENT, world.a_task)) == 1

    world.tick()
    world.drive(1)  # integrated
    assert world.row(saved["handoff_id"])["status"] == handoff.INTEGRATED and world.task().status == "done"
    integrated = world.ref()
    (close,) = world.closes()
    assert close["status"] == "reserved"

    # Write 2: A's Beads close, made by a gateway that died before recording it.
    (claimed,) = runs.claim_actions(world.conn, executor_id="exec-dead", kinds=[rel.CLOSE_KIND])
    inputs = runs.action_inputs(claimed)
    dead = Recorder()
    done = bcl.close_issue(inputs["repo_path"], A, inputs["actor"], inputs["reason"], bd=BD,
                           env=world.beads.env, runner=dead)
    assert done.closed and closes(dead, A) == 1
    closed_at = world.beads.show(A)["closed_at"]

    step = _restart(world)
    assert claimed["id"] in step.unknown
    world.drive(3)
    (close,) = world.closes()
    assert (close["status"], close["outcome"]) == ("accepted", "succeeded")
    assert closes(world.recorder, A) == 0  # the restarted gateway never closed it again
    issue = world.beads.show(A)
    assert issue["status"] == "closed" and issue["closed_at"] == closed_at and integrated in issue["close_reason"]
    assert world.commits() == base_commits + 1

    # B is released and claimable, once.
    world.tick()
    assert world.b().status == "ready"
    assert kb.claim_task(world.conn, world.b_task) is not None

    assert_invariants(world.conn, world.run_id, guard, {world.a_task: 0, world.b_task: 0}, repo=world.repo,
                      ref=REF, base=world.base, integrations=1)
    assert [c for c in world.recorder.calls if "create" in c] == []  # no duplicate Beads issue
