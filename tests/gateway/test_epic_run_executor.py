"""The epic-run executor runs external actions outside the board lock
(hermes-agent-dkt.10).

Acceptance:
* while a verify action, a Beads read and a staging read are each held open,
  an unrelated ready card on the same board is claimed on the next tick;
* a restart mid-tick creates no duplicates.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

from gateway.epic_run_executor import ActionKindRegistry, ActionOutcome, EpicRunExecutor
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_epic_runs as runs

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    kb.init_db()
    return home


@pytest.fixture
def all_assignees_spawnable(monkeypatch):
    from hermes_cli import profiles
    monkeypatch.setattr(profiles, "profile_exists", lambda name: True)


@pytest.fixture
def conn(kanban_home):
    c = kbc.connect()
    try:
        yield c
    finally:
        c.close()


@pytest.fixture
def phases(monkeypatch):
    # Only the test's own phases run: the dispatcher tick's built-in ones are not installed (dkt.51).
    from hermes_cli import kanban_run_phases
    monkeypatch.setattr(kanban_run_phases, "install_run_phases", lambda: None)
    saved = dict(runs._PHASES)
    runs._PHASES.clear()  # nor any an earlier tick in this process installed
    try:
        yield runs.register_run_phase
    finally:
        runs._PHASES.clear()
        runs._PHASES.update(saved)


@pytest.fixture
def executors():
    made: list[EpicRunExecutor] = []

    def _make(registry, **kwargs):
        ex = EpicRunExecutor(lambda: [kb.DEFAULT_BOARD], registry=registry, **kwargs)
        made.append(ex)
        return ex

    try:
        yield _make
    finally:
        for ex in made:
            ex.shutdown(wait=False)


def _statuses(conn, run_id) -> list[tuple[str, str]]:
    return [(a["kind"], a["status"]) for a in runs.list_actions(conn, run_id)]


def _wait_for(predicate, timeout=10.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def test_unrelated_card_is_claimed_while_external_actions_are_held_open(
    conn, phases, executors, all_assignees_spawnable,
):
    release = threading.Event()
    entered: set[str] = set()
    lock = threading.Lock()

    def _blocking(action):
        with lock:
            entered.add(action.inputs["what"])
        assert release.wait(60), "test never released the action"
        return ActionOutcome("succeeded", {"saw": action.inputs["what"]})

    registry = ActionKindRegistry()
    registry.register("verify", _blocking)
    registry.register("observe", _blocking)

    run_id = runs.create_run(conn, epic_id="bd-1", base_sha="h1")

    def _reserve(ctx):
        ctx.reserve("verify", inputs={"what": "verify", "candidate": "c1"})
        ctx.reserve("observe", inputs={"what": "beads"})
        ctx.reserve("observe", inputs={"what": "staging"})

    phases("probe", _reserve)
    kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: 1)  # the run step reserves
    executor = executors(registry)
    started = executor.poll_once()
    assert sorted(a.inputs["what"] for a in started) == ["beads", "staging", "verify"]
    assert _wait_for(lambda: entered == {"verify", "beads", "staging"})

    try:
        tid = kb.create_task(conn, title="unrelated", assignee="alice")
        t0 = time.monotonic()
        res = kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: 4242)
        elapsed = time.monotonic() - t0
        assert tid in [s[0] for s in res.spawned]
        assert kb.get_task(conn, tid).status == "running"
        assert elapsed < 5.0
        # All three are still open while the card was claimed.
        assert sorted(_statuses(conn, run_id)) == [
            ("observe", "running"), ("observe", "running"), ("verify", "running"),
        ]
    finally:
        release.set()

    assert executor.wait_idle(timeout=10)
    res = kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: 1)
    assert len(res.epic_run_step.accepted) == 3
    assert sorted(_statuses(conn, run_id)) == [
        ("observe", "accepted"), ("observe", "accepted"), ("verify", "accepted"),
    ]


def test_a_handler_that_raises_leaves_the_outcome_unknown(conn, phases, executors):
    registry = ActionKindRegistry()

    def _explodes(action):
        raise ConnectionError("staging went away mid-deploy")

    registry.register("deploy", _explodes)
    run_id = runs.create_run(conn, epic_id="bd-1", base_sha="h1")
    phases("deploy", lambda ctx: ctx.reserve("deploy", inputs={"sha": "c1"}))
    runs.run_step(conn)
    executor = executors(registry)
    (action,) = executor.poll_once()
    assert action.operation_id == f"{run_id}/{action.key}"
    assert executor.wait_idle(timeout=10)
    result = runs.run_step(conn)
    assert result.unknown == [action.id]
    assert _statuses(conn, run_id) == [("deploy", "unknown"), ("observe", "reserved")]
    # Never repeated: only the settle observation runs (hermes-agent-dkt.11).
    assert [a.kind for a in executor.poll_once()] == ["observe"]


def test_kinds_without_an_implementation_stay_reserved(conn, phases, executors):
    registry = ActionKindRegistry()
    registry.register("observe", lambda a: ActionOutcome("succeeded"))
    run_id = runs.create_run(conn, epic_id="bd-1", base_sha="h1")
    phases("mix", lambda ctx: (ctx.reserve("claim", inputs={"issue": "bd-1.1"}),
                               ctx.reserve("observe", inputs={"what": "beads"})))
    runs.run_step(conn)
    executor = executors(registry)
    assert [a.kind for a in executor.poll_once()] == ["observe"]
    assert executor.wait_idle(timeout=10)
    assert ("claim", "reserved") in _statuses(conn, run_id)


def test_registry_refuses_unknown_kinds():
    with pytest.raises(ValueError):
        ActionKindRegistry().register("teleport", lambda a: ActionOutcome("succeeded"))


def test_poll_never_exceeds_the_worker_bound(conn, phases, executors):
    release = threading.Event()
    registry = ActionKindRegistry()
    registry.register("observe", lambda a: (release.wait(60), ActionOutcome("succeeded"))[1])
    run_id = runs.create_run(conn, epic_id="bd-1", base_sha="h1")
    phases("many", lambda ctx: [ctx.reserve("observe", inputs={"i": i}) for i in range(5)])
    runs.run_step(conn)
    executor = executors(registry, max_workers=2)
    try:
        assert len(executor.poll_once()) == 2
        assert executor.poll_once() == []
        assert sum(1 for _k, s in _statuses(conn, run_id) if s == "reserved") == 3
    finally:
        release.set()
    assert executor.wait_idle(timeout=10)
    assert len(executor.poll_once()) == 2


_EXECUTOR_PROCESS = textwrap.dedent(
    """
    import sys, threading
    from pathlib import Path
    from gateway.epic_run_executor import ActionKindRegistry, EpicRunExecutor
    from hermes_cli import kanban_db_connect as kbc

    db_path, marker = Path(sys.argv[1]), Path(sys.argv[2])
    entered = set()
    lock = threading.Lock()

    def hold_open(action):
        with lock:
            entered.add(action.kind)
            if entered == {"verify", "deploy"}:
                marker.write_text("held")
        threading.Event().wait()  # until the process is killed

    registry = ActionKindRegistry()
    registry.register("verify", hold_open)
    registry.register("deploy", hold_open)
    ex = EpicRunExecutor(lambda: ["default"], registry=registry,
                         connect=lambda board: kbc.connect(db_path=db_path))
    ex.poll_once()
    threading.Event().wait()
    """
)


def test_a_gateway_restart_with_actions_in_flight_creates_no_duplicates(
    conn, phases, executors, tmp_path,
):
    run_id = runs.create_run(conn, epic_id="bd-1", base_sha="h1")

    def _reserve(ctx):
        ctx.reserve("verify", inputs={"candidate": "c1"})
        ctx.reserve("deploy", inputs={"sha": "c1"})

    phases("probe", _reserve)
    kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: 1)
    verify_id, deploy_id = [a["id"] for a in runs.list_actions(conn, run_id)]

    marker = tmp_path / "held"
    proc = subprocess.Popen(
        [sys.executable, "-c", _EXECUTOR_PROCESS, str(kb.kanban_db_path()), str(marker)],
        cwd=REPO_ROOT, env=dict(os.environ), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    try:
        assert _wait_for(marker.exists, timeout=90), proc.stderr.read1().decode() if proc.poll() else ""
    finally:
        proc.send_signal(signal.SIGKILL)
        proc.wait(timeout=30)

    # The new gateway's first tick: the startup run step settles the dead
    # executor's actions; then ticks and polls keep going.
    calls: list[str] = []
    registry = ActionKindRegistry()
    registry.register("verify", lambda a: (calls.append("verify"), ActionOutcome("succeeded"))[1])
    registry.register("deploy", lambda a: (calls.append("deploy"), ActionOutcome("succeeded"))[1])
    executor = executors(registry)
    kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: 1, epic_run_startup=True)
    for _ in range(3):
        executor.poll_once()
        assert executor.wait_idle(timeout=10)
        kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: 1)

    rows = {a["id"]: a for a in runs.list_actions(conn, run_id) if a["kind"] != "observe"}
    assert set(rows) == {verify_id, deploy_id}           # no duplicate rows
    assert calls == ["verify"]                            # the read re-ran once
    assert (rows[verify_id]["status"], rows[verify_id]["attempts"]) == ("accepted", 2)
    assert rows[deploy_id]["status"] == "unknown"         # held, not repeated
    reserved = [e for e in runs.list_events(conn, run_id) if e["kind"] == "action_reserved"]
    assert sorted(e["action_id"] for e in reserved
                  if not e["payload"].count("observe:settle:")) == [verify_id, deploy_id]
