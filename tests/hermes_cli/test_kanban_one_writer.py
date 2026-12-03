"""One writer per worktree (hermes-agent-dkt.8, beads-epic-runner task 1.7).

Spec: design Durability Decision 6; requirement "One writer per worktree": a silent worker's
reservation is kept until it and every process it started are confirmed gone.

Every test uses real processes: the dispatcher spawns a real worker (its own session, as
``_default_spawn`` does), and the worker starts a child in a session of its own, as Hermes's
tools do. The test SIGSTOPs both and drives real dispatcher ticks past the claim TTL. A new
attempt is a call to the spawn function, which records whether the earlier worker and child were
still alive at that moment.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from hermes_cli import kanban_attempt_tree as tree
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_epic_run_chat as chat
from hermes_cli import kanban_epic_runs as runs
from hermes_cli import kanban_run_admission as adm
from hermes_cli import kanban_run_cards as rc

# Real signals to the test's own processes: once a worker dies its child is re-parented outside the
# test's process subtree, where the autouse live-system guard would refuse to signal it.
pytestmark = [pytest.mark.usefixtures("epic_beads_healthy"), pytest.mark.live_system_guard_bypass]

# The worker: start a child in its own session (as the terminal tool does), say its PID, wait.
_WORKER = (
    "import subprocess, sys, time\n"
    "child = subprocess.Popen(['sleep', '300'], start_new_session=True)\n"
    "open(sys.argv[1], 'w').write(str(child.pid))\n"
    "time.sleep(300)\n"
)
_BASE = "4b825dc642cb6eb9a060e54bf8d69288fbee4904"


@pytest.fixture
def kanban_home(tmp_path, monkeypatch, all_assignees_spawnable):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for var in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_DB", "HERMES_KANBAN_RUN_ID", "HERMES_KANBAN_BOARD"):
        monkeypatch.delenv(var, raising=False)
    # A short claim TTL so a test can sleep past it; no launch grace for the dead-worker sweep.
    monkeypatch.setenv("HERMES_KANBAN_CLAIM_TTL_SECONDS", "1")
    monkeypatch.setenv("HERMES_KANBAN_CRASH_GRACE_SECONDS", "0")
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


def _alive(pid: int) -> bool:
    return kbd._pid_alive(pid)


class Workers:
    """Spawns real workers for the dispatcher and kills every process it started at teardown."""

    def __init__(self, tmp_path: Path):
        self.tmp_path = tmp_path
        self.procs: list[subprocess.Popen] = []
        self.children: list[int] = []
        self.spawns: list[dict] = []  # one per attempt: which earlier processes were still alive

    def spawn(self, task, workspace, board=None):
        earlier = [p.pid for p in self.procs] + list(self.children)
        self.spawns.append({"task": task.id, "attempt": task.current_run_id,
                            "earlier_alive": [pid for pid in earlier if _alive(pid)]})
        pid_file = self.tmp_path / f"child-{len(self.spawns)}.pid"
        proc = subprocess.Popen([sys.executable, "-c", _WORKER, str(pid_file)],
                                start_new_session=True, stdin=subprocess.DEVNULL)
        self.procs.append(proc)
        deadline = time.time() + 15
        while not (pid_file.exists() and pid_file.read_text().strip()):
            assert time.time() < deadline, "worker never started its child"
            time.sleep(0.05)
        self.children.append(int(pid_file.read_text()))
        return proc.pid

    @property
    def worker(self) -> int:
        return self.procs[0].pid

    @property
    def child(self) -> int:
        return self.children[0]

    def stop_both(self) -> None:
        os.kill(self.worker, signal.SIGSTOP)
        os.kill(self.child, signal.SIGSTOP)

    def cleanup(self) -> None:
        for pid in self.children + [p.pid for p in self.procs]:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        for proc in self.procs:
            try:
                proc.wait(timeout=5)
            except Exception:
                pass


@pytest.fixture
def workers(tmp_path):
    w = Workers(tmp_path)
    try:
        yield w
    finally:
        w.cleanup()
        for pid in w.children + [p.pid for p in w.procs]:
            deadline = time.time() + 5
            while _alive(pid) and time.time() < deadline:
                time.sleep(0.05)
            assert not _alive(pid), f"test process {pid} survived cleanup"


def _run_card(conn, home):
    run_id = runs.create_run(conn, epic_id="bd-epic", terms={"width_limit": 1},
                             origin={"session_id": "chat-a", "home": str(home)})
    with kb.write_txn(conn):
        conn.execute("INSERT INTO epic_run_requirements (run_id, issue_id, title, created_at, updated_at) "
                     "VALUES (?, 'bd-1', 'bd-1', 1, 1)", (run_id,))
    adm.set_requirement_scope(conn, run_id, "bd-1", ["src/a"])
    return run_id, rc.create_run_card(conn, run_id=run_id, issue_id="bd-1", title="bd-1", assignee="alice")


def _tick(conn, workers):
    return kbd.dispatch_once(conn, spawn_fn=workers.spawn)


def _task(conn, tid):
    return conn.execute("SELECT status, claim_lock, current_run_id, worker_pid FROM tasks WHERE id = ?",
                        (tid,)).fetchone()


def _past_ttl():
    time.sleep(2.2)  # claim times are whole seconds


def _silent_for_two_hours(conn, tid):
    """The worker has sent no heartbeat for longer than the stale-heartbeat backstop (1 h)."""
    with kb.write_txn(conn):
        then = int(time.time()) - 7200
        conn.execute("UPDATE tasks SET last_heartbeat_at = ? WHERE id = ?", (then, tid))
        conn.execute("UPDATE task_runs SET last_heartbeat_at = ? WHERE task_id = ? AND ended_at IS NULL", (then, tid))


def _start_attempt(conn, workers, tid, *, checkpoint=True):
    """Tick 1 claims the card and spawns the real worker; tick 2 records the worker's child."""
    _tick(conn, workers)
    attempt = _task(conn, tid)["current_run_id"]
    assert _task(conn, tid)["status"] == "running" and len(workers.spawns) == 1
    if checkpoint:
        with kb.write_txn(conn):
            kb._append_event(conn, tid, "run_checkout", {"attempt": attempt, "base": _BASE}, run_id=attempt)
    assert kbd.heartbeat_worker(conn, tid, expected_run_id=attempt)
    _tick(conn, workers)
    assert tree.survivors(conn, attempt) == [workers.child]
    return attempt


def _writer(conn, run_id, tid):
    status = chat.chat_status(conn, run_id)
    (writer,) = [w for w in status["writers"] if w["task_id"] == tid]
    return writer, chat.format_status(status)


# --------------------------------------------------------------------------
# Acceptance
# --------------------------------------------------------------------------

def test_stopped_worker_and_child_hold_the_card_until_both_are_gone(conn, kanban_home, workers, monkeypatch):
    """SIGSTOP a worker and its child past the claim TTL: no new attempt starts until both are
    gone, and status shows the heartbeat age and the last checkpoint."""
    run_id, tid = _run_card(conn, kanban_home)
    attempt = _start_attempt(conn, workers, tid)
    workers.stop_both()

    # Past the claim TTL with a recent heartbeat: the stopped worker keeps its claim.
    _past_ttl()
    _tick(conn, workers)
    assert len(workers.spawns) == 1
    assert _task(conn, tid)["current_run_id"] == attempt and _task(conn, tid)["status"] == "running"
    writer, text = _writer(conn, run_id, tid)
    assert writer["heartbeat_age"] is not None and writer["heartbeat_age"] >= 1
    assert writer["last_checkpoint"]["kind"] == "base" and writer["last_checkpoint"]["sha"] == _BASE
    assert "heartbeat" in text and f"last checkpoint base {_BASE[:12]} (attempt {attempt})" in text

    # Silent past the backstop: the sweep kills the worker. Its child does not die (the reaper is
    # disabled here, standing in for a process a signal cannot end), so the claim is held.
    monkeypatch.setattr("agent.transports.process_tree.reap_snapshotted", lambda *a, **k: None)
    _silent_for_two_hours(conn, tid)
    _past_ttl()
    _tick(conn, workers)
    assert not _alive(workers.worker) and _alive(workers.child)
    assert len(workers.spawns) == 1, "a new attempt started beside the old attempt's child"
    task = _task(conn, tid)
    assert task["status"] == "running" and task["current_run_id"] == attempt
    deferred = conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND run_id = ? AND kind = 'reclaim_deferred' "
        "ORDER BY id DESC LIMIT 1", (tid, attempt)).fetchone()
    assert deferred is not None and str(workers.child) in deferred["payload"]
    writer, text = _writer(conn, run_id, tid)
    assert writer["held"] == [workers.child]
    assert writer["heartbeat_age"] >= 7200 and writer["last_checkpoint"]["sha"] == _BASE
    assert f"held until its worker and processes {workers.child} are gone" in text
    assert "heartbeat 120m ago" in text and "last checkpoint base" in text

    # Later ticks (the dead-worker sweep included) keep holding while the child lives.
    _past_ttl()
    _tick(conn, workers)
    assert len(workers.spawns) == 1 and _task(conn, tid)["current_run_id"] == attempt

    # The child goes: only now does the next attempt start.
    os.kill(workers.child, signal.SIGKILL)
    deadline = time.time() + 5
    while _alive(workers.child) and time.time() < deadline:
        time.sleep(0.05)
    _tick(conn, workers)
    assert len(workers.spawns) == 2
    assert workers.spawns[1]["earlier_alive"] == []
    assert _task(conn, tid)["current_run_id"] != attempt


def test_silent_worker_reclaim_ends_its_stopped_child_before_the_next_attempt(conn, kanban_home, workers):
    """With signals working, the stale-claim sweep ends the worker and then its stopped child
    (SIGTERM, then SIGKILL); the next attempt starts with both already gone."""
    _run_id, tid = _run_card(conn, kanban_home)
    attempt = _start_attempt(conn, workers, tid)
    workers.stop_both()
    _silent_for_two_hours(conn, tid)
    _past_ttl()

    _tick(conn, workers)

    assert len(workers.spawns) == 2
    assert workers.spawns[1]["earlier_alive"] == []
    assert _task(conn, tid)["current_run_id"] != attempt
    assert tree.survivors(conn, attempt) == []


def test_ordinary_card_dead_worker_child_is_ended_before_a_new_attempt(conn, workers):
    """Ordinary cards keep one worktree across attempts, so the rule applies to them too: a worker
    that died leaving a stopped child gets no successor until the child is gone."""
    tid = kb.create_task(conn, title="ordinary", assignee="alice")
    attempt = _start_attempt(conn, workers, tid, checkpoint=False)
    workers.stop_both()
    os.kill(workers.worker, signal.SIGKILL)
    workers.procs[0].wait(timeout=5)

    _tick(conn, workers)

    assert len(workers.spawns) == 2
    assert workers.spawns[1]["earlier_alive"] == []
    assert _task(conn, tid)["current_run_id"] != attempt


def test_dead_worker_sweep_holds_while_a_child_survives(conn, workers, monkeypatch):
    """The dead-worker sweep holds the claim (before the claim TTL runs out) while a child the
    worker started survives, and says so once, not once per tick."""
    monkeypatch.setenv("HERMES_KANBAN_CLAIM_TTL_SECONDS", "600")  # only the dead-worker sweep acts
    tid = kb.create_task(conn, title="ordinary", assignee="alice")
    attempt = _start_attempt(conn, workers, tid, checkpoint=False)
    monkeypatch.setattr("agent.transports.process_tree.reap_snapshotted", lambda *a, **k: None)
    os.kill(workers.worker, signal.SIGKILL)
    workers.procs[0].wait(timeout=5)

    _tick(conn, workers)
    _tick(conn, workers)

    assert len(workers.spawns) == 1
    task = _task(conn, tid)
    assert task["status"] == "running" and task["current_run_id"] == attempt
    holds = conn.execute("SELECT COUNT(*) FROM task_events WHERE task_id = ? AND kind = 'reclaim_deferred' "
                         "AND payload LIKE '%worker_gone_processes_alive%'", (tid,)).fetchone()[0]
    assert holds == 1  # recorded once, not once per tick
