"""The run step creates one run card per required issue (hermes-agent-dkt.46).

Acceptance: confirming a run with A -> B creates exactly two run cards, linked A before B, with
limits and route; a restart mid-creation creates no duplicates; repair rows get no card here.
Plus one walking skeleton: the real kickoff, the dispatcher tick's run step, then A is claimable
while B stays in ``todo``.
"""

from __future__ import annotations

import json

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_epic_run_beads_health as beads_health
from hermes_cli import kanban_epic_runs as runs
from hermes_cli import kanban_run_card_phase as phase
from hermes_cli import kanban_run_release as rel
from hermes_cli.kanban_run_cards import create_run_card
from tests.hermes_cli.test_kanban_epic_run_start import (ORIGIN, ROUTE, FakeReader, _confirm, _issue,
                                                         _kwargs)
from tests.hermes_cli.test_kanban_epic_run_start import conn, kanban_home  # fixtures

A, B = "bd-a", "bd-b"


@pytest.fixture(autouse=True)
def _phase_installed():
    phase.install()
    yield
    runs.unregister_run_phase(phase.PHASE_NAME)


def _start(conn, tmp_path):
    """Confirm a run with A -> B through the real kickoff; return its ID."""
    reader = FakeReader([_issue(A), _issue(B, deps=[A])])
    return _confirm(conn, _kwargs(tmp_path, reader))


def _settle_beads(conn, run_id, *, healthy=True):
    """Play the executor for the run's Beads health check."""
    check = beads_health.latest_check(conn, run_id)
    claimed = runs.claim_actions(conn, kinds=["observe"])
    assert [a["id"] for a in claimed] == [check["id"]]
    assert runs.record_action_result(conn, check["id"], outcome="succeeded",
                                     result={"healthy": healthy, "summary": "checked"})


def _step(conn):
    result = runs.run_step(conn)
    assert not result.errors, result.errors
    return result


def _cards(conn, run_id):
    return {r["issue_id"]: r["task_id"] for r in conn.execute(
        "SELECT issue_id, task_id FROM epic_run_requirements WHERE run_id = ? ORDER BY id", (run_id,))}


def _run_tasks(conn, run_id):
    return conn.execute("SELECT * FROM tasks WHERE created_by = ? ORDER BY rowid",
                        (f"epic-run:{run_id}",)).fetchall()


def test_confirming_a_run_with_a_then_b_creates_two_linked_cards_with_limits_and_route(conn, tmp_path):
    run_id = _start(conn, tmp_path)
    _settle_beads(conn, run_id)
    _step(conn)

    cards = _cards(conn, run_id)
    tasks = _run_tasks(conn, run_id)
    assert len(tasks) == 2 and set(cards) == {A, B} and all(cards.values())
    assert [t["id"] for t in tasks] == [cards[A], cards[B]]  # A is created before B
    assert kb.parent_ids(conn, cards[B]) == [cards[A]]
    assert kb.parent_ids(conn, cards[A]) == []
    status = {iid: kb.get_task(conn, tid).status for iid, tid in cards.items()}
    assert status == {A: "ready", B: "todo"}

    run = runs.get_run(conn, run_id)
    limits = json.loads(run["terms"])["card_limits"]
    assignee = phase.run_worker_assignee()
    for iid, tid in cards.items():
        task = kb.get_task(conn, tid)
        assert task.title == f"title {iid}" and iid in (task.body or "")
        assert task.assignee == assignee
        assert (task.workspace_kind, task.workspace_path) == ("worktree", run["repo"])
        assert task.max_runtime_seconds == limits["max_runtime_seconds"]
        assert task.goal_max_turns == limits["max_turns"]
        assert (task.model_override, task.provider_override) == (ROUTE["model"], ROUTE["provider"])
        origin = conn.execute("SELECT payload FROM task_events WHERE task_id = ? AND kind = 'chat_origin'",
                              (tid,)).fetchone()
        assert origin is not None and json.loads(origin["payload"])["session_id"] == ORIGIN["session_id"]
    created = [json.loads(e["payload"])["issue_id"] for e in runs.list_events(conn, run_id)
               if e["kind"] == "card_created"]
    assert created == [A, B]


def test_no_cards_until_the_runs_beads_health_check_passes(conn, tmp_path):
    run_id = _start(conn, tmp_path)
    _step(conn)  # the confirmation check is still reserved
    assert not any(_cards(conn, run_id).values()) and not _run_tasks(conn, run_id)

    _settle_beads(conn, run_id, healthy=False)
    _step(conn)
    assert beads_health.beads_health_status(conn, run_id)["state"] == "unhealthy"
    assert not any(_cards(conn, run_id).values()) and not _run_tasks(conn, run_id)


def test_a_restart_mid_creation_creates_no_duplicates(conn, tmp_path, monkeypatch):
    run_id = _start(conn, tmp_path)
    _settle_beads(conn, run_id)
    real, calls = kb.create_task, []

    def crash_on_second(*args, **kwargs):
        calls.append(kwargs.get("title"))
        if len(calls) == 2:
            raise RuntimeError("process died mid-creation")
        return real(*args, **kwargs)

    monkeypatch.setattr(kb, "create_task", crash_on_second)
    assert runs.run_step(conn).errors  # the step for this run rolled back
    assert not _run_tasks(conn, run_id) and not any(_cards(conn, run_id).values())

    monkeypatch.setattr(kb, "create_task", real)
    _step(conn)
    _step(conn)  # and again: nothing new
    cards = _cards(conn, run_id)
    assert len(_run_tasks(conn, run_id)) == 2 and all(cards.values())
    assert kb.parent_ids(conn, cards[B]) == [cards[A]]


def test_a_card_that_already_exists_is_kept_and_only_the_missing_one_is_created(conn, tmp_path):
    run_id = _start(conn, tmp_path)
    _settle_beads(conn, run_id)
    a_card = create_run_card(conn, run_id=run_id, issue_id=A, title="made before the restart")
    _step(conn)
    cards = _cards(conn, run_id)
    assert cards[A] == a_card and len(_run_tasks(conn, run_id)) == 2
    assert kb.parent_ids(conn, cards[B]) == [a_card]
    assert kb.get_task(conn, cards[B]).status == "todo"


def test_repair_rows_get_no_card_here(conn, tmp_path):
    run_id = _start(conn, tmp_path)
    _settle_beads(conn, run_id)
    conn.execute(
        "INSERT INTO epic_run_requirements (run_id, issue_id, title, repair_of, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, 0, 0)", (run_id, f"{A}~repair", "Repair integration of A", A))
    conn.commit()
    _step(conn)
    cards = _cards(conn, run_id)
    assert cards[f"{A}~repair"] is None
    assert cards[A] and cards[B] and len(_run_tasks(conn, run_id)) == 2


def test_the_run_worker_assignee_honours_kanban_default_assignee(monkeypatch):
    from hermes_cli import config as config_mod
    monkeypatch.setattr(config_mod, "load_config_readonly", lambda: {"kanban": {"default_assignee": "runner"}})
    monkeypatch.setattr(kbd, "_profile_exists_fn", lambda: (lambda name: name == "runner"))
    assert phase.run_worker_assignee() == "runner"
    monkeypatch.setattr(kbd, "_profile_exists_fn", lambda: (lambda name: False))
    from hermes_cli.profiles import get_active_profile_name
    assert phase.run_worker_assignee() == (get_active_profile_name() or "default")


@pytest.mark.usefixtures("epic_beads_healthy")
def test_walking_skeleton_kickoff_to_a_claimable_first_card(conn, tmp_path):
    """The real kickoff, then the dispatcher tick's own run step (with every phase it installs):
    A's card is ready and claimable, and B's waits in ``todo`` on A's integration."""
    runs.unregister_run_phase(phase.PHASE_NAME)  # the tick installs it itself
    run_id = _start(conn, tmp_path)
    _settle_beads(conn, run_id)

    result = kbd._run_epic_run_step(conn)
    assert result is not None and not result.errors, result and result.errors
    cards = _cards(conn, run_id)
    assert all(cards.values())
    assert kb.get_task(conn, cards[A]).status == "ready"
    assert kb.get_task(conn, cards[B]).status == "todo"
    assert rel.readiness(conn, run_id)[B]["waiting_on"] == [f"{A} is not integrated yet"]

    assert kb.claim_task(conn, cards[A]) is not None
    assert kb.get_task(conn, cards[A]).status == "running"
    assert kb.claim_task(conn, cards[B]) is None
    assert kb.get_task(conn, cards[B]).status == "todo"
