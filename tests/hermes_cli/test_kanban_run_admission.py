"""One admission check on every run-card claim path (hermes-agent-dkt.15).

Spec: beads-epic-runner, design Decision 11; requirements "Independent issues run in
parallel through one admission check" and "Status shows what limits parallelism".
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from hermes_cli import kanban as kc
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_epic_runs as runs
from hermes_cli import kanban_run_admission as adm
from hermes_cli import kanban_run_cards as rc


@pytest.fixture(autouse=True)
def _beads_healthy(monkeypatch):
    """These tests are not about Beads health: treat every run's Beads as healthy.
    (The real hook refuses a run card until its run has a healthy Beads check.)"""
    from hermes_cli import kanban_run_admission as _adm
    monkeypatch.setattr(_adm, "_DEFAULT_CHECKS_INSTALLED", True)
    monkeypatch.setitem(_adm._CHECKS, "beads_health", (_adm.BEADS_UNAVAILABLE, lambda conn, member: None))


@pytest.fixture
def kanban_home(tmp_path, monkeypatch, all_assignees_spawnable):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for var in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_DB", "HERMES_KANBAN_RUN_ID", "HERMES_KANBAN_BOARD"):
        monkeypatch.delenv(var, raising=False)
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    return home


@pytest.fixture
def conn(kanban_home):
    c = kbc.connect()
    try:
        yield c
    finally:
        c.close()


def _spawner(spawned: list):
    def spawn(task, workspace, board=None):
        spawned.append(task.id)
    return spawn


def _run(conn, issues: dict, *, width=None, status="active"):
    """A run whose required issues map issue id -> declared scope; returns (run_id, {issue: task})."""
    run_id = runs.create_run(conn, epic_id="bd-epic", terms={"width_limit": width} if width else {},
                             status=status)
    with kb.write_txn(conn):
        for issue_id in issues:
            conn.execute(
                "INSERT INTO epic_run_requirements (run_id, issue_id, title, created_at, updated_at) "
                "VALUES (?, ?, ?, 1, 1)", (run_id, issue_id, issue_id),
            )
    cards = {}
    for issue_id, scope in issues.items():
        adm.set_requirement_scope(conn, run_id, issue_id, scope)
        cards[issue_id] = rc.create_run_card(conn, run_id=run_id, issue_id=issue_id,
                                             title=issue_id, assignee="alice")
    return run_id, cards


def _status(conn, tid):
    return kb.get_task(conn, tid).status


def _rejections(conn, tid):
    return [json.loads(r[0]) for r in conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'claim_rejected' ORDER BY id", (tid,))]


def _run_events(conn, run_id, kind):
    return [json.loads(r[0]) for r in conn.execute(
        "SELECT payload FROM epic_run_events WHERE run_id = ? AND kind = ? ORDER BY id", (run_id, kind))]


# --- Acceptance: a paused run refuses a CLI claim -----------------------------------------

def test_paused_run_refuses_cli_claim(conn):
    run_id, cards = _run(conn, {"bd-1": ["src/a"]})
    runs.set_run_status(conn, run_id, "paused")
    tid = cards["bd-1"]

    out = kc.run_slash(f"claim {tid}")

    assert "paused" in out and f"run {run_id} is paused" in out
    assert _status(conn, tid) == "ready"
    assert [r["admission"] for r in _rejections(conn, tid)] == ["paused"]
    # Resume restarts admissions through the same path.
    runs.set_run_status(conn, run_id, "active")
    assert "Claimed" in kc.run_slash(f"claim {tid}")
    assert _status(conn, tid) == "running"


def test_paused_run_refuses_dispatcher_and_review_claims(conn):
    run_id, cards = _run(conn, {"bd-1": ["src/a"], "bd-2": ["src/b"]})
    runs.set_run_status(conn, run_id, "paused")
    spawned: list = []
    kbd.dispatch_once(conn, spawn_fn=_spawner(spawned))
    assert spawned == []
    conn.execute("UPDATE tasks SET status = 'review' WHERE id = ?", (cards["bd-2"],))
    assert kb.claim_review_task(conn, cards["bd-2"]) is None
    assert _status(conn, cards["bd-2"]) == "review"
    # A repeated refusal for the same reason is one event, not one per tick.
    kbd.dispatch_once(conn, spawn_fn=_spawner(spawned))
    assert len(_rejections(conn, cards["bd-1"])) == 1


def test_ended_run_refuses(conn):
    run_id, cards = _run(conn, {"bd-1": ["src/a"]})
    runs.set_run_status(conn, run_id, "incomplete")
    refusal = adm.check_claim(conn, cards["bd-1"])
    assert refusal is not None and refusal.reason == adm.RUN_NOT_ACTIVE
    assert kb.claim_task(conn, cards["bd-1"]) is None


# --- Acceptance: two non-overlapping ready issues on the same tick ------------------------

def test_two_non_overlapping_ready_issues_are_admitted_on_the_same_tick(conn):
    run_id, cards = _run(conn, {"bd-1": ["hermes_cli/kanban.py"], "bd-2": ["tools"]}, width=2)
    spawned: list = []

    res = kbd.dispatch_once(conn, spawn_fn=_spawner(spawned))

    assert sorted(spawned) == sorted(cards.values())
    assert len(res.spawned) == 2
    status = adm.parallelism_status(conn, run_id)
    assert sorted(w["issue_id"] for w in status["writers"]) == ["bd-1", "bd-2"]
    assert status["peak_overlap"] == 2
    assert status["next_waiting"] is None and status["fault"] is False
    assert [e["writers"] for e in _run_events(conn, run_id, adm.ADMITTED_EVENT)] == [1, 2]


def test_overlapping_scope_waits_and_status_names_it(conn):
    run_id, cards = _run(conn, {"bd-1": ["hermes_cli"], "bd-2": ["hermes_cli/kanban.py"]}, width=2)
    spawned: list = []
    kbd.dispatch_once(conn, spawn_fn=_spawner(spawned))
    assert spawned == [cards["bd-1"]]
    waiting = adm.parallelism_status(conn, run_id)["next_waiting"]
    assert waiting["issue_id"] == "bd-2" and waiting["reason"] == adm.SCOPE_OVERLAP
    assert "bd-1" in waiting["detail"]


def test_unscoped_issue_runs_alone(conn):
    run_id, _cards = _run(conn, {"bd-1": None, "bd-2": ["src/b"]}, width=2)
    spawned: list = []
    kbd.dispatch_once(conn, spawn_fn=_spawner(spawned))
    assert len(spawned) == 1
    waiting = adm.parallelism_status(conn, run_id)["next_waiting"]
    assert waiting["reason"] == adm.SCOPE_OVERLAP and "unscoped" in waiting["detail"]


def test_width_limit_is_the_lane_cap(conn):
    run_id, _cards = _run(conn, {"bd-1": ["a"], "bd-2": ["b"], "bd-3": ["c"]}, width=2)
    spawned: list = []
    kbd.dispatch_once(conn, spawn_fn=_spawner(spawned))
    assert len(spawned) == 2
    status = adm.parallelism_status(conn, run_id)
    assert status["next_waiting"]["reason"] == adm.LANE_CAP and status["fault"] is False


def test_scope_overlap_is_path_aware():
    assert adm.scopes_overlap(["src"], ["src/x.py"])
    assert adm.scopes_overlap(["src/x.py"], ["src/x.py"])
    assert not adm.scopes_overlap(["src"], ["srcs/x.py"])
    assert not adm.scopes_overlap(["a/b"], ["a/c"])


# --- Acceptance: a host limit is named, with no fault logged ------------------------------

def test_host_limit_is_named_with_no_fault_logged(conn, caplog):
    run_id, _cards = _run(conn, {"bd-1": ["a"], "bd-2": ["b"]}, width=2)
    spawned: list = []
    with caplog.at_level(logging.WARNING):
        kbd.dispatch_once(conn, spawn_fn=_spawner(spawned), max_in_progress=1)

    assert len(spawned) == 1
    status = adm.parallelism_status(conn, run_id, capacity=adm.Capacity(max_in_progress=1))
    waiting = status["next_waiting"]
    assert waiting["reason"] == adm.HOST_LIMIT
    assert "kanban.max_in_progress=1" in waiting["detail"]
    assert status["fault"] is False
    assert _run_events(conn, run_id, adm.FAULT_EVENT) == []
    assert not [r for r in caplog.records if "waits with no reason" in r.getMessage()]


def test_cli_claim_meets_the_configured_host_limit(conn, kanban_home):
    (kanban_home / "config.yaml").write_text("kanban:\n  max_in_progress: 1\n")
    from hermes_cli import config as cfg
    if hasattr(cfg, "_CONFIG_CACHE"):
        cfg._CONFIG_CACHE.clear()  # pragma: no cover - cache shape is the config module's
    assert adm.configured_capacity().max_in_progress == 1
    _run_id, cards = _run(conn, {"bd-1": ["a"], "bd-2": ["b"]}, width=2)
    assert kb.claim_task(conn, cards["bd-1"]) is not None

    out = kc.run_slash(f"claim {cards['bd-2']}")

    assert "host_limit" in out and _status(conn, cards["bd-2"]) == "ready"


def test_profile_limit_is_named(conn):
    run_id, _cards = _run(conn, {"bd-1": ["a"], "bd-2": ["b"]}, width=2)
    spawned: list = []
    kbd.dispatch_once(conn, spawn_fn=_spawner(spawned), max_in_progress_per_profile=1)
    assert len(spawned) == 1
    status = adm.parallelism_status(conn, run_id, capacity=adm.Capacity(max_in_progress_per_profile=1))
    assert status["next_waiting"]["reason"] == adm.PROFILE_LIMIT and status["fault"] is False


def test_free_lane_with_no_reason_is_logged_as_a_fault_once(conn, caplog):
    run_id, _cards = _run(conn, {"bd-1": ["a"]}, width=2)
    # Nothing dispatched: a lane is free, the card is ready and nothing holds it.
    with caplog.at_level(logging.WARNING):
        assert adm.log_parallelism_faults(conn) == [run_id]
        assert adm.log_parallelism_faults(conn) == [run_id]
    assert len(_run_events(conn, run_id, adm.FAULT_EVENT)) == 1
    assert any("waits with no reason" in r.getMessage() for r in caplog.records)


# --- Other refusals ------------------------------------------------------------------------

def test_stopped_card_is_refused_until_unblocked(conn):
    _run_id, cards = _run(conn, {"bd-1": ["a"]})
    tid = cards["bd-1"]
    assert kb.claim_task(conn, tid) is not None
    assert kb.reclaim_task(conn, tid, signal_fn=lambda *_: None)  # a run card's reclaim is a stop
    conn.execute("UPDATE tasks SET status = 'ready' WHERE id = ?", (tid,))  # moved without unblocking

    assert kb.claim_task(conn, tid) is None
    assert _rejections(conn, tid)[-1]["admission"] == adm.STOPPED
    conn.execute("UPDATE tasks SET status = 'blocked' WHERE id = ?", (tid,))
    assert kb.unblock_task(conn, tid)  # the explicit unblock clears the stop
    assert adm.check_claim(conn, tid) is None


def test_beads_health_hook_refuses_and_defaults_to_healthy(conn):
    run_id, cards = _run(conn, {"bd-1": ["a"]})
    adm.register_beads_health_check(lambda _conn, member: "bd context resolves to another board")
    try:
        refusal = adm.check_claim(conn, cards["bd-1"])
        assert refusal.reason == adm.BEADS_UNAVAILABLE
        assert "another board" in refusal.detail
        assert kb.claim_task(conn, cards["bd-1"]) is None
        status = adm.parallelism_status(conn, run_id)
        assert status["next_waiting"]["reason"] == adm.BEADS_UNAVAILABLE
    finally:
        adm.unregister_admission_check("beads_health")
    assert adm.check_claim(conn, cards["bd-1"]) is None


def test_a_check_that_raises_refuses(conn):
    _run_id, cards = _run(conn, {"bd-1": ["a"]})

    def broken(_conn, _member):
        raise RuntimeError("bd hung")
    adm.register_admission_check("claim_confirmed", broken, reason="owner_claim")
    try:
        assert adm.check_claim(conn, cards["bd-1"]).reason == "owner_claim"
    finally:
        adm.unregister_admission_check("claim_confirmed")


def test_ordinary_cards_are_not_gated(conn):
    run_id, _cards = _run(conn, {"bd-1": ["a"]})
    runs.set_run_status(conn, run_id, "paused")
    plain = kb.create_task(conn, title="plain", assignee="alice")
    assert adm.check_claim(conn, plain) is None
    assert kb.claim_task(conn, plain) is not None


def test_dependency_is_named_for_a_todo_card(conn):
    run_id, cards = _run(conn, {"bd-1": ["a"], "bd-2": ["b"]}, width=2)
    kb.link_tasks(conn, cards["bd-1"], cards["bd-2"])
    assert kb.claim_task(conn, cards["bd-1"]) is not None
    waiting = adm.parallelism_status(conn, run_id)["next_waiting"]
    assert waiting["issue_id"] == "bd-2" and waiting["reason"] == adm.DEPENDENCY
    assert cards["bd-1"] in waiting["detail"]


def test_scope_column_is_added_to_older_boards(conn, kanban_home):
    conn.execute("ALTER TABLE epic_run_requirements DROP COLUMN scope")
    conn.close()
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    with kbc.connect() as fresh:
        cols = {r[1] for r in fresh.execute("PRAGMA table_info(epic_run_requirements)")}
    assert "scope" in cols


def test_without_a_healthy_beads_check_the_real_hook_refuses(monkeypatch):
    """The 2.3 health check is wired into admission on every claim path."""
    from hermes_cli import kanban_run_admission as adm
    from hermes_cli import kanban_epic_run_beads_health as bh

    monkeypatch.setattr(adm, "_DEFAULT_CHECKS_INSTALLED", False)
    monkeypatch.delitem(adm._CHECKS, "beads_health", raising=False)
    adm._install_default_checks()
    reason, check = adm._CHECKS["beads_health"]
    assert reason == adm.BEADS_UNAVAILABLE
    assert check is bh._admission_check
