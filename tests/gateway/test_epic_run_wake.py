"""Runs advance on their own events, not the 60-second tick (hermes-agent-dkt.61).

Acceptance:
* a worker's exit, then each executor result, steps the run promptly while the tick interval is far
  longer than the test (the tick never comes);
* wakes coalesce: many events make a bounded number of steps;
* a wake and a tick racing never run an action twice.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from gateway.epic_run_executor import ActionKindRegistry, ActionOutcome, EpicRunExecutor
from gateway.epic_run_wake import RunWaker, sleep_until_next_tick
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_epic_runs as runs
from hermes_cli import kanban_run_wake

TICK_NEVER = 3600.0  # far longer than any test here: only a wake can step the run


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
    from hermes_cli import kanban_run_phases
    monkeypatch.setattr(kanban_run_phases, "install_run_phases", lambda: None)
    saved = dict(runs._PHASES)
    runs._PHASES.clear()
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


@pytest.fixture
def no_listener():
    kanban_run_wake.set_listener(None)
    try:
        yield
    finally:
        kanban_run_wake.set_listener(None)


def _tick(executor: EpicRunExecutor) -> None:
    """What the gateway runs on a tick or a wake: the board tick (run step first), then the executor."""
    with contextlib.closing(kbc.connect()) as c:
        kbd.dispatch_once(c, spawn_fn=lambda *a, **k: None)
    executor.poll_once()


def _accepted_kinds(run_id: str) -> list[str]:
    with contextlib.closing(kbc.connect()) as c:
        return sorted(a["kind"] for a in runs.list_actions(c, run_id) if a["status"] == "accepted")


# --------------------------------------------------------------------------
# A worker's exit, then each executor result, steps the run without the tick
# --------------------------------------------------------------------------

def test_worker_exit_and_action_results_step_the_run_without_the_tick(conn, phases, executors):
    # The worker exits when the test closes its stdin, after the tick has seen it running.
    worker = subprocess.Popen([sys.executable, "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE)
    kbd._note_spawned_worker(worker.pid)  # as _default_spawn does for a real worker
    try:
        def _after_worker(ctx):
            # Like the handoff phase: nothing happens until the card's worker has exited.
            if kbd._pid_alive(worker.pid):
                return
            ctx.reserve("verify", inputs={"what": "verify"})
            if "verify" in {a["kind"] for a in ctx.actions("accepted")}:
                ctx.reserve("integrate", inputs={"what": "integrate"})

        phases("after_worker", _after_worker)
        run_id = runs.create_run(conn, epic_id="bd-61", base_sha="h1")

        registry = ActionKindRegistry()
        registry.register("verify", lambda a: ActionOutcome("succeeded", {"saw": "verify"}))
        registry.register("integrate", lambda a: ActionOutcome("succeeded", {"saw": "integrate"}))
        waker = RunWaker(probes=[("worker_exit", kbd.poll_worker_exits)], min_gap_seconds=0.05)
        executor = executors(registry, on_recorded=lambda a, _o: waker.request(f"action:{a.kind}"))
        _tick(executor)  # the tick: the worker is still running, so nothing is reserved
        assert _accepted_kinds(run_id) == []
        assert runs.list_actions(conn, run_id) == []
        worker.stdin.close()  # the worker finishes; from here only wakes can step the run

        seen: list[list[str]] = []

        async def _step(reasons):
            seen.append(reasons)
            await asyncio.to_thread(_tick, executor)

        async def _main():
            return await asyncio.wait_for(sleep_until_next_tick(
                TICK_NEVER, waker, _step,
                running=lambda: _accepted_kinds(run_id) != ["integrate", "verify"],
            ), timeout=15)

        t0 = time.monotonic()
        steps = asyncio.run(_main())
        elapsed = time.monotonic() - t0
    finally:
        worker.kill()
        worker.wait()

    assert _accepted_kinds(run_id) == ["integrate", "verify"]
    assert elapsed < 10, f"took {elapsed:.1f}s"
    flat = [r for reasons in seen for r in reasons]
    assert "worker_exit" in flat
    assert "action:verify" in flat and "action:integrate" in flat
    assert steps == len(seen) >= 3


def test_poll_worker_exits_reports_each_exit_once_and_reaps_nothing():
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.3)"])
    kbd._note_spawned_worker(child.pid)
    try:
        assert child.pid not in kbd.poll_worker_exits()
        deadline = time.monotonic() + 10
        found: list[int] = []
        while time.monotonic() < deadline and child.pid not in found:
            found = kbd.poll_worker_exits()
            time.sleep(0.02)
        assert child.pid in found
        assert child.pid not in kbd.poll_worker_exits()  # once
        # Not reaped: the exit status is still there for reap_worker_zombies.
        pid, _status = os.waitpid(child.pid, os.WNOHANG)
        assert pid == child.pid
    finally:
        with contextlib.suppress(Exception):
            child.kill()


# --------------------------------------------------------------------------
# Coalescing
# --------------------------------------------------------------------------

def test_many_wakes_make_a_bounded_number_of_steps():
    waker = RunWaker(min_gap_seconds=0.2)
    steps: list[list[str]] = []

    async def _step(reasons):
        steps.append(reasons)
        await asyncio.sleep(0.2)  # a step takes a while; events keep arriving meanwhile

    def _flood():
        for i in range(200):
            waker.request(f"e{i % 7}")
            time.sleep(0.002)

    async def _main():
        flood = threading.Thread(target=_flood)
        flood.start()
        try:
            return await sleep_until_next_tick(1.5, waker, _step)
        finally:
            flood.join()

    t0 = time.monotonic()
    count = asyncio.run(_main())
    elapsed = time.monotonic() - t0
    assert 1 <= count <= 5, steps
    assert count == len(steps)
    assert {r for s in steps for r in s} == {f"e{i}" for i in range(7)}
    # Wakes do not move the tick: the sleep still ends at its interval.
    assert 1.4 <= elapsed < 2.5


def test_no_wake_no_step():
    async def _step(_reasons):
        raise AssertionError("no wake was requested")

    assert asyncio.run(sleep_until_next_tick(1.0, RunWaker(), _step)) == 0


def test_request_wake_reaches_the_listener_in_process(no_listener):
    got: list[str] = []
    kanban_run_wake.set_listener(got.append)
    kanban_run_wake.request_wake("run_confirmed")
    assert got == ["run_confirmed"]


def test_request_wake_from_another_process_uses_the_wake_file(kanban_home, no_listener):
    path = kanban_run_wake.wake_file_path()
    waker = RunWaker(wake_file=path, min_gap_seconds=0.0)
    steps: list[list[str]] = []

    async def _step(reasons):
        steps.append(reasons)

    async def _main():
        signal_from = asyncio.get_running_loop().run_in_executor(None, _other_process_wakes, kanban_home)
        count = await sleep_until_next_tick(1.5, waker, _step)
        await signal_from
        return count

    assert asyncio.run(_main()) >= 1
    assert ["wake_file"] in steps


def _other_process_wakes(home: Path) -> None:
    time.sleep(0.2)
    env = {**os.environ, "HERMES_HOME": str(home)}
    subprocess.run([sys.executable, "-c",
                    "from hermes_cli.kanban_run_wake import request_wake; request_wake('cli')"],
                   check=True, env=env, cwd=str(Path(__file__).resolve().parents[2]))


def test_resume_and_answer_wake_the_dispatcher(conn, no_listener):
    from hermes_cli import kanban_epic_run_chat as chat
    got: list[str] = []
    kanban_run_wake.set_listener(got.append)
    run_id = runs.create_run(conn, epic_id="bd-61b", base_sha="h1", status="paused")
    chat.set_status_from_chat(conn, run_id, "active")
    with kb.write_txn(conn):
        runs.record_question(conn, run_id, "q:1", "Which way?")
    assert chat.answer_question(conn, run_id, "left")["outcome"] == "applied"
    assert got == ["run_resumed", "question_answered"]
    # A pause admits nothing new, so it wakes nothing.
    chat.set_status_from_chat(conn, run_id, "paused")
    assert got == ["run_resumed", "question_answered"]


# --------------------------------------------------------------------------
# A wake and a tick racing never run an action twice
# --------------------------------------------------------------------------

class _SlowClaimConnection:
    """A board connection that pauses after reading what a claim may take, so two claimers that
    were not kept single-writer would both see the same reserved row."""

    def __init__(self, inner):
        self._inner = inner

    def execute(self, sql, *args):
        cur = self._inner.execute(sql, *args)
        if sql.startswith("SELECT run_id, kind, status FROM epic_run_actions"):
            time.sleep(0.03)
        return cur

    def __getattr__(self, name):
        return getattr(self._inner, name)


def _slow_claim_connect(board):
    return _SlowClaimConnection(kbc.connect(board=board))


def test_a_wake_and_a_tick_racing_run_each_action_once(conn, phases, executors):
    calls: dict[str, int] = {}
    lock = threading.Lock()

    def _handler(action):
        with lock:
            calls[action.key] = calls.get(action.key, 0) + 1
        time.sleep(0.05)
        return ActionOutcome("succeeded", {"saw": action.inputs["what"]})

    gate = threading.Event()  # reserve only once both the tick and the wake steps are spinning

    def _reserve(ctx):
        if not gate.is_set():
            return
        for i in range(4):
            ctx.reserve("verify", inputs={"what": f"v{i}"})
        if len([a for a in ctx.actions("accepted") if a["kind"] == "verify"]) == 4:
            ctx.reserve("integrate", inputs={"what": "integrate"})

    phases("race", _reserve)
    run_id = runs.create_run(conn, epic_id="bd-61c", base_sha="h1")
    registry = ActionKindRegistry()
    registry.register("verify", _handler)
    registry.register("integrate", _handler)
    waker = RunWaker(min_gap_seconds=0.0, settle_seconds=0.0)
    executor = executors(registry, on_recorded=lambda a, _o: waker.request(f"action:{a.kind}"),
                         connect=_slow_claim_connect)

    done = threading.Event()

    def _finished() -> bool:
        return _accepted_kinds(run_id).count("integrate") == 1

    def _ticker():
        # A tick on another thread at the same time as the wake steps (and another dispatcher
        # process would be no different): the dispatch lock and the claim CAS keep it single-writer.
        while not done.is_set():
            _tick(executor)
            time.sleep(0.01)

    def _flood():
        while not done.is_set():
            waker.request("flood")
            time.sleep(0.005)

    async def _step(_reasons):
        await asyncio.to_thread(_tick, executor)

    async def _main():
        threads = [threading.Thread(target=_ticker), threading.Thread(target=_flood)]
        for t in threads:
            t.start()
        asyncio.get_running_loop().call_later(0.3, gate.set)
        try:
            await asyncio.wait_for(sleep_until_next_tick(
                TICK_NEVER, waker, _step, running=lambda: not _finished()), timeout=20)
        finally:
            done.set()
            for t in threads:
                t.join()

    asyncio.run(_main())
    executor.wait_idle(timeout=5)
    _tick(executor)

    assert calls and all(n == 1 for n in calls.values()), calls
    assert len(calls) == 5
    actions = runs.list_actions(conn, run_id)
    assert sorted(a["kind"] for a in actions) == ["integrate"] + ["verify"] * 4
    assert all(a["status"] == "accepted" and int(a["attempts"]) == 1 for a in actions)
    events = [e["kind"] for e in runs.list_events(conn, run_id)]
    assert events.count("action_accepted") == 5


def test_executor_reports_each_recorded_result_once(conn, phases, executors):
    seen: list[tuple[str, str]] = []

    def _on_recorded(action, outcome):
        with contextlib.closing(kbc.connect()) as c:
            row = c.execute("SELECT status FROM epic_run_actions WHERE id = ?", (action.id,)).fetchone()
        seen.append((action.kind, row["status"]))

    phases("one", lambda ctx: ctx.reserve("verify", inputs={"what": "v"}))
    runs.create_run(conn, epic_id="bd-61d", base_sha="h1")
    registry = ActionKindRegistry()
    registry.register("verify", lambda a: ActionOutcome("succeeded"))
    executor = executors(registry, on_recorded=_on_recorded)
    kbd.dispatch_once(conn, spawn_fn=lambda *a, **k: None)
    assert len(executor.poll_once()) == 1
    assert executor.wait_idle(timeout=5)
    # The callback runs once the result is on the row, so the step it wakes will see it.
    assert seen == [("verify", "finished")]
