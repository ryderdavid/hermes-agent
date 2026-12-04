"""Epic-run tables and the board-local run step (hermes-agent-dkt.10).

Spec: beads-epic-runner, design Decision 1; requirements "The run step is
board-local" and "Action results are accepted only when they still match".
"""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_epic_runs as runs

REPO_ROOT = Path(__file__).resolve().parents[2]
RUN_TABLES = (
    "epic_runs", "epic_run_requirements", "epic_run_actions",
    "epic_run_questions", "epic_run_events",
)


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
def phases(monkeypatch):
    """Register phases for one test; restore the registries afterwards. Only the test's own phases
    run: the dispatcher tick's built-in ones are not installed (hermes-agent-dkt.51)."""
    from hermes_cli import kanban_run_phases
    monkeypatch.setattr(kanban_run_phases, "install_run_phases", lambda: None)
    saved_phases = dict(runs._PHASES)
    saved_rules = dict(runs._ACTION_RULES)
    runs._PHASES.clear()  # nor any an earlier tick in this process installed
    try:
        yield runs.register_run_phase
    finally:
        runs._PHASES.clear()
        runs._PHASES.update(saved_phases)
        runs._ACTION_RULES.clear()
        runs._ACTION_RULES.update(saved_rules)


def _tables(conn) -> set[str]:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def _action(conn, action_id):
    return conn.execute("SELECT * FROM epic_run_actions WHERE id = ?", (action_id,)).fetchone()


def _event_kinds(conn, run_id) -> list[str]:
    return [e["kind"] for e in runs.list_events(conn, run_id)]


def _finish(conn, action_id, outcome="succeeded", result=None, reason=None):
    """Play the executor: claim one action and report its outcome."""
    claimed = runs.claim_actions(conn)
    assert action_id in [r["id"] for r in claimed]
    assert runs.record_action_result(conn, action_id, outcome=outcome, result=result or {}, reason=reason)


# --- tables -------------------------------------------------------------------

def test_fresh_board_has_the_five_run_tables(conn):
    assert set(RUN_TABLES) <= _tables(conn)


def test_existing_board_gains_the_run_tables_on_init(kanban_home):
    """A board created before this change gets the tables through the usual init."""
    path = kb.kanban_db_path()
    with kbc.connect_closing() as c:
        for table in RUN_TABLES:
            c.execute(f"DROP TABLE {table}")
        c.commit()
        assert not set(RUN_TABLES) & _tables(c)
    kb.init_db(path)
    with kbc.connect_closing() as c:
        assert set(RUN_TABLES) <= _tables(c)


def test_action_key_is_stable_and_unique_per_run(conn):
    key = runs.action_key("verify", {"candidate": "abc"}, "h1")
    assert key == runs.action_key("verify", {"candidate": "abc"}, "h1")
    assert key != runs.action_key("verify", {"candidate": "abc"}, "h2")
    run_id = runs.create_run(conn, epic_id="bd-1", base_sha="h1")
    sql = ("INSERT INTO epic_run_actions (run_id, action_key, kind, status, reserved_at) "
           "VALUES (?, ?, 'verify', 'reserved', 0)")
    with kb.write_txn(conn):
        conn.execute(sql, (run_id, key))
    import sqlite3
    with pytest.raises(sqlite3.IntegrityError):
        with kb.write_txn(conn):
            conn.execute(sql, (run_id, key))


# --- the run step on the dispatcher tick ---------------------------------------

def test_run_step_is_a_noop_on_a_board_without_runs(conn):
    before = conn.total_changes
    result = runs.run_step(conn)
    assert result.runs == 0 and not result.reserved
    assert conn.total_changes == before


def test_every_tick_runs_the_step_and_dry_run_writes_nothing(conn, phases):
    run_id = runs.create_run(conn, epic_id="bd-1", base_sha="h1")
    phases("probe", lambda ctx: ctx.reserve("observe", inputs={"what": "beads"}))

    dry = kbd.dispatch_once(conn, dry_run=True)
    assert dry.epic_run_step is None
    assert runs.list_actions(conn, run_id) == []

    res = kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: 1)
    assert res.epic_run_step is not None and len(res.epic_run_step.reserved) == 1
    (action,) = runs.list_actions(conn, run_id)
    assert (action["kind"], action["status"], action["expected_head"]) == ("observe", "reserved", "h1")


def test_tick_without_runs_reports_an_empty_step(conn):
    res = kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: 1)
    assert isinstance(res.epic_run_step, runs.RunStepResult)
    assert res.epic_run_step.runs == 0


def test_a_failing_phase_never_costs_the_tick(conn, phases, all_assignees_spawnable):
    runs.create_run(conn, epic_id="bd-1", base_sha="h1")

    def _boom(ctx):
        ctx.reserve("observe", inputs={"what": "x"})
        raise RuntimeError("phase exploded")

    phases("boom", _boom)
    tid = kb.create_task(conn, title="unrelated", assignee="alice")
    res = kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: 4242)
    assert tid in [s[0] for s in res.spawned]
    assert res.epic_run_step.errors and not res.epic_run_step.reserved
    assert conn.execute("SELECT COUNT(*) FROM epic_run_actions").fetchone()[0] == 0


def test_reserving_the_same_intent_twice_is_one_action(conn, phases):
    run_id = runs.create_run(conn, epic_id="bd-1", base_sha="h1")
    phases("probe", lambda ctx: ctx.reserve("observe", inputs={"what": "beads"}))
    for _ in range(3):
        runs.run_step(conn)
    assert len(runs.list_actions(conn, run_id)) == 1
    assert _event_kinds(conn, run_id).count("action_reserved") == 1


def test_unknown_kind_cannot_be_reserved(conn, phases):
    runs.create_run(conn, epic_id="bd-1", base_sha="h1")
    phases("bad", lambda ctx: ctx.reserve("teleport"))
    result = runs.run_step(conn)
    assert result.errors and "teleport" in result.errors[0]


# --- result acceptance ---------------------------------------------------------

def test_a_matching_result_is_accepted(conn, phases):
    run_id = runs.create_run(conn, epic_id="bd-1", base_sha="h1")
    accepted: list[dict] = []
    phases("probe", lambda ctx: ctx.reserve("verify", inputs={"candidate": "c1"}))
    runs.register_action_rules(
        "verify", on_accept=lambda ctx, a: accepted.append(runs.action_result(a)),
    )
    (aid,) = runs.run_step(conn).reserved
    _finish(conn, aid, result={"passed": True})
    result = runs.run_step(conn)
    assert result.accepted == [aid]
    assert _action(conn, aid)["status"] == "accepted"
    assert accepted == [{"passed": True}]
    assert "action_accepted" in _event_kinds(conn, run_id)


def test_a_result_for_a_moved_head_is_rejected_with_the_reason(conn, phases):
    run_id = runs.create_run(conn, epic_id="bd-1", base_sha="h1")
    phases("probe", lambda ctx: ctx.reserve("verify", inputs={"candidate": "c1"}))
    (aid,) = runs.run_step(conn).reserved
    runs.claim_actions(conn)
    runs.set_expected_head(conn, run_id, "h2")  # the run moved while verify ran
    runs.unregister_run_phase("probe")
    assert runs.record_action_result(conn, aid, outcome="succeeded", result={"passed": True})
    result = runs.run_step(conn)
    assert result.rejected == [aid]
    row = _action(conn, aid)
    assert row["status"] == "rejected"
    assert "h1" in row["reason"] and "h2" in row["reason"]
    assert "action_rejected" in _event_kinds(conn, run_id)


def test_a_kind_rule_can_reject_on_its_inputs(conn, phases):
    run_id = runs.create_run(conn, epic_id="bd-1", base_sha="h1", terms={"target": "staging-a"})
    phases("probe", lambda ctx: ctx.reserve("smoke", inputs={"target": "staging-b"}))
    runs.register_action_rules(
        "smoke",
        match=lambda run, a: None if runs.action_inputs(a)["target"] == "staging-a" else "wrong target",
    )
    (aid,) = runs.run_step(conn).reserved
    _finish(conn, aid)
    assert runs.run_step(conn).rejected == [aid]
    assert _action(conn, aid)["reason"] == "wrong target"
    assert run_id


def test_an_unknown_outcome_stays_pending_and_is_not_run_again(conn, phases):
    run_id = runs.create_run(conn, epic_id="bd-1", base_sha="h1")
    phases("deploy", lambda ctx: ctx.reserve("deploy", inputs={"sha": "c1"}))
    (aid,) = runs.run_step(conn).reserved
    _finish(conn, aid, outcome="unknown", reason="acknowledgement lost")
    result = runs.run_step(conn)
    assert result.unknown == [aid] and not result.accepted
    row = _action(conn, aid)
    assert (row["status"], row["reason"]) == ("unknown", "acknowledgement lost")
    # Not re-reserved under a new key, not claimed again, and it holds the
    # run's exclusive slot so no other deploy/integrate/publish starts. Only a
    # read-only settle observation is reserved for it (hermes-agent-dkt.11).
    for _ in range(2):
        runs.run_step(conn)
    phases("integrate", lambda ctx: ctx.reserve("integrate", inputs={"sha": "c1"}))
    runs.run_step(conn)
    assert runs.claim_actions(conn) == []
    kinds = [(a["kind"], a["status"]) for a in runs.list_actions(conn, run_id)]
    assert kinds == [("deploy", "unknown"), ("observe", "reserved"), ("integrate", "reserved")]


def test_only_the_holding_executor_can_report(conn, phases):
    runs.create_run(conn, epic_id="bd-1", base_sha="h1")
    phases("probe", lambda ctx: ctx.reserve("observe", inputs={"what": "beads"}))
    (aid,) = runs.run_step(conn).reserved
    runs.claim_actions(conn, executor_id="exec-a")
    assert not runs.record_action_result(conn, aid, outcome="succeeded", executor_id="exec-b")
    assert runs.record_action_result(conn, aid, outcome="succeeded", executor_id="exec-a")
    assert not runs.record_action_result(conn, aid, outcome="failed", executor_id="exec-a")


def test_a_paused_run_records_results_but_starts_nothing(conn, phases):
    run_id = runs.create_run(conn, epic_id="bd-1", base_sha="h1")
    phases("probe", lambda ctx: ctx.reserve("deploy", inputs={"sha": "c1"}))
    (aid,) = runs.run_step(conn).reserved
    runs.claim_actions(conn)
    runs.set_run_status(conn, run_id, "paused")
    runs.record_action_result(conn, aid, outcome="succeeded", result={"revision": "c1"})
    phases("more", lambda ctx: ctx.reserve("observe", inputs={"what": "staging"}))
    result = runs.run_step(conn)
    assert result.accepted == [aid]       # the real effect is recorded
    assert result.reserved == []          # no new work while paused
    with kb.write_txn(conn):
        conn.execute(
            "INSERT INTO epic_run_actions (run_id, action_key, kind, status, reserved_at) "
            "VALUES (?, 'k', 'observe', 'reserved', 0)", (run_id,),
        )
    assert runs.claim_actions(conn) == []  # and the executor starts nothing


# --- executor limits (claim) ---------------------------------------------------

def test_one_exclusive_action_per_run_at_a_time(conn, phases):
    run_a = runs.create_run(conn, epic_id="bd-a", base_sha="h1")
    run_b = runs.create_run(conn, epic_id="bd-b", base_sha="h1")

    def _reserve(ctx):
        for kind in ("integrate", "publish", "deploy"):
            ctx.reserve(kind, inputs={"sha": "c1"})

    phases("exclusive", _reserve)
    runs.run_step(conn)
    first = runs.claim_actions(conn)
    assert sorted((r["run_id"], r["kind"]) for r in first) == sorted(
        [(run_a, "integrate"), (run_b, "integrate")]
    )
    assert runs.claim_actions(conn) == []
    _id = first[0]["id"]
    runs.record_action_result(conn, _id, outcome="succeeded")
    assert runs.claim_actions(conn) == []  # finished but not yet settled
    runs.run_step(conn)
    (nxt,) = runs.claim_actions(conn)
    assert (nxt["run_id"], nxt["kind"]) == (first[0]["run_id"], "publish")


def test_verify_actions_are_bounded_per_run(conn, phases):
    runs.create_run(conn, epic_id="bd-1", base_sha="h1")
    phases("verify", lambda ctx: [ctx.reserve("verify", inputs={"c": i}) for i in range(4)])
    runs.run_step(conn)
    claimed = runs.claim_actions(conn)
    assert len(claimed) == runs.MAX_VERIFY_PER_RUN
    assert runs.claim_actions(conn) == []
    runs.record_action_result(conn, claimed[0]["id"], outcome="succeeded")
    assert len(runs.claim_actions(conn)) == 1


def test_claim_skips_kinds_the_executor_cannot_run(conn, phases):
    runs.create_run(conn, epic_id="bd-1", base_sha="h1")
    phases("mix", lambda ctx: (ctx.reserve("claim", inputs={"i": 1}), ctx.reserve("observe")))
    runs.run_step(conn)
    (row,) = runs.claim_actions(conn, kinds={"observe"})
    assert row["kind"] == "observe"


# --- restarts ------------------------------------------------------------------

_CRASH_MID_STEP = textwrap.dedent(
    """
    import os, sys
    from pathlib import Path
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli import kanban_epic_runs as runs

    def crash_after_reserving(ctx):
        ctx.reserve("observe", inputs={"what": "beads"})
        ctx.reserve("claim", inputs={"issue": "bd-1.1"})
        os._exit(17)  # the process dies inside the run's transaction

    runs.register_run_phase("probe", crash_after_reserving)
    conn = kbc.connect(db_path=Path(sys.argv[1]))
    runs.run_step(conn)
    """
)


def test_a_restart_mid_tick_creates_no_duplicates(conn, phases):
    run_id = runs.create_run(conn, epic_id="bd-1", base_sha="h1")
    db_path = kb.kanban_db_path()
    proc = subprocess.run(
        [sys.executable, "-c", _CRASH_MID_STEP, str(db_path)],
        cwd=REPO_ROOT, env=dict(os.environ), capture_output=True, text=True, timeout=120, check=False,
    )
    assert proc.returncode == 17, proc.stderr
    assert runs.list_actions(conn, run_id) == []  # rolled back with the process

    def _reserve(ctx):
        ctx.reserve("observe", inputs={"what": "beads"})
        ctx.reserve("claim", inputs={"issue": "bd-1.1"})

    phases("probe", _reserve)
    kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: 1, epic_run_startup=True)
    kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: 1)
    assert [a["kind"] for a in runs.list_actions(conn, run_id)] == ["observe", "claim"]
    assert _event_kinds(conn, run_id).count("action_reserved") == 2


def test_startup_settles_actions_a_dead_process_left_running(conn, phases):
    run_id = runs.create_run(conn, epic_id="bd-1", base_sha="h1")
    phases("probe", lambda ctx: (ctx.reserve("verify", inputs={"c": 1}),
                                 ctx.reserve("deploy", inputs={"sha": "c1"})))
    verify_id, deploy_id = runs.run_step(conn).reserved
    runs.claim_actions(conn, executor_id="exec-dead")

    # An ordinary tick (e.g. a CLI dispatch) leaves another executor's work alone.
    runs.run_step(conn)
    assert {_action(conn, verify_id)["status"], _action(conn, deploy_id)["status"]} == {"running"}

    result = kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: 1, epic_run_startup=True).epic_run_step
    assert result.requeued == [verify_id] and result.unknown == [deploy_id]
    assert _action(conn, verify_id)["status"] == "reserved"   # a read: safe to run again
    assert _action(conn, deploy_id)["status"] == "unknown"    # may have happened: held
    # No new deploy; only a settle observation for it (hermes-agent-dkt.11).
    assert [(a["kind"], a["status"]) for a in runs.list_actions(conn, run_id)] == [
        ("verify", "reserved"), ("deploy", "unknown"), ("observe", "reserved"),
    ]
    # This process's own running actions are never treated as interrupted.
    runs.claim_actions(conn)
    assert runs.run_step(conn, startup=True).requeued == []
    assert _action(conn, verify_id)["executor_id"] == runs.EXECUTOR_INSTANCE_ID
