"""The Android project board's run reads agree with ``/epic status`` (hermes-agent-7wa.3, .4).

``epic_runs.live`` lists the open runs on a project's repository and each required issue's phase from
the same reader ``/epic status`` prints; ``epic_runs.card`` is one issue's journey, with a step the
tables hold nothing for reported as such. These drive the real run step, executor, handoff,
verification and integration on a disposable repository (the 4.2a delivery world).
"""

from __future__ import annotations

from pathlib import Path

import pytest

from hermes_cli import kanban_run_issue_status as st
from hermes_cli import project_epic_runs as per
from tests.hermes_cli.test_kanban_run_delivery import (
    FEATURE, adapters, conn, installed, kanban_home, world,
)

pytestmark = pytest.mark.usefixtures("epic_beads_healthy")


def card_of(live: dict, issue_id: str) -> dict:
    (found,) = [c for c in live["cards"] if c["issue_id"] == issue_id]
    return found


def test_a_run_on_the_project_repository_is_listed_with_each_issues_phase(world):
    world.set_terms()
    world.drive(1)
    live = per.live(world.conn, Path(world.repo))
    (run,) = live["runs"]
    assert run["run_id"] == world.run_id and run["total"] >= 1
    entry = card_of(live, "ep-1.1")
    expected = next(i for i in st.issue_phases(world.conn, world.run_id) if i["issue_id"] == "ep-1.1")
    assert entry["phase"] == per.PHASE_KEYS[expected["phase"]], "the phone and /epic status must agree"
    assert live["cursor"] >= 0


def test_a_running_attempt_is_live_and_says_where_it_runs(world):
    world.set_terms()
    world.drive(1)
    world.start_attempt()
    entry = card_of(per.live(world.conn, Path(world.repo)), "ep-1.1")
    assert entry["phase"] == "running" and entry["live"] is True and entry["needs_you"] is False
    assert entry["attempt"] == 1 and entry["attempt_started_at"] is not None


def test_a_run_on_another_repository_is_not_this_projects(world, tmp_path):
    world.set_terms()
    elsewhere = tmp_path / "another-project"
    elsewhere.mkdir()
    assert per.live(world.conn, elsewhere) == {"runs": [], "cards": [], "cursor": per.live(world.conn, elsewhere)["cursor"]}


def test_a_worktree_of_the_same_repository_is_the_same_project(world):
    world.set_terms()
    world.drive(1)
    sibling = world.repo.parent / "board-worktree"
    import subprocess
    subprocess.run(["git", "-C", str(world.repo), "worktree", "add", "-q", "--detach", str(sibling)], check=True)
    try:
        assert [r["run_id"] for r in per.live(world.conn, sibling)["runs"]] == [world.run_id]
    finally:
        subprocess.run(["git", "-C", str(world.repo), "worktree", "remove", "--force", str(sibling)], check=False)


def test_the_journey_before_any_attempt_is_pending_not_done(world):
    world.set_terms()
    world.drive(1)
    journey = per.card(world.conn, world.run_id, "ep-1.1")
    assert journey["picked_up"] == {"state": per.PENDING} and journey["attempts"] == []
    for step in ("handoff", "verification", "landing", "closed_in_beads"):
        assert journey[step]["state"] == per.PENDING, step


def test_a_delivered_issue_shows_every_step_with_its_evidence(world, adapters):
    world.set_terms()
    world.drive(2)
    world.hand_off(FEATURE, rounds=5)
    journey = per.card(world.conn, world.run_id, "ep-1.1")
    assert journey["picked_up"]["state"] == per.DONE_STATE and journey["picked_up"]["base_sha"] == world.base
    assert journey["attempts"] and journey["attempts"][0]["n"] == 1
    assert journey["handoff"]["state"] == per.DONE_STATE and journey["handoff"]["handoff_id"]
    assert journey["verification"]["state"] == per.DONE_STATE and journey["verification"]["checks"]
    assert all(c["passed"] for c in journey["verification"]["checks"])
    assert journey["landing"] == {"state": per.DONE_STATE, "sha": journey["landing"]["sha"]}
    assert journey["landing"]["sha"]
    # Landed is not closed: closure is its own step, from Beads.
    assert journey["closed_in_beads"]["state"] in (per.DONE_STATE, per.PENDING)
    from tui_gateway.contracts.project_board import EpicRunCardResult, EpicRunsLiveResult
    EpicRunCardResult.model_validate(journey)
    EpicRunsLiveResult.model_validate({"project_id": "p", **per.live(world.conn, Path(world.repo))})


def test_unknown_run_or_issue_is_not_found(world):
    world.set_terms()
    with pytest.raises(LookupError):
        per.card(world.conn, "er_nope", "ep-1.1")
    with pytest.raises(LookupError):
        per.card(world.conn, world.run_id, "ep-9.9")


def test_no_epic_tables_yet_means_no_runs(tmp_path):
    import sqlite3
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE task_events (id INTEGER PRIMARY KEY)")
    assert per.live(conn, tmp_path) == {"runs": [], "cards": [], "cursor": 0}
