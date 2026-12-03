"""Store outages stop new work, not progress (hermes-agent-dkt.9, task 1.8).

Spec: beads-epic-runner design, Durability Decision 7 ("Store outages"); requirement "A store
outage stops new work, not progress", scenario "Beads is unavailable".

Acceptance: with Beads unreadable, no run card is admitted, running cards continue, and restoring
Beads resumes the run without duplicates. Beads is a real bd board in a disposable repository under
pytest's tmp dir (bd's ``HOME`` and ``TMPDIR`` point there). Hermes reaches it through a failing
``bd`` wrapper first on ``PATH``: it fails every call while Beads is "unreadable" and runs the real
bd otherwise. (Renaming
the database folder is not used: bd 1.2.2 creates a fresh empty database on the next write, so the
board would come back empty instead of unreadable.) No real board is read or written.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

from gateway import epic_run_beads_claims as gw_claims
from gateway import epic_run_beads_close as gw_close
from gateway import epic_run_beads_health as gw_health
from gateway import epic_run_discoveries as gw_discoveries
from gateway.epic_run_executor import ActionKindRegistry, EpicRunExecutor, ObserverRegistry, ObserveTargets
from hermes_cli import beads_discoveries as bdisc
from hermes_cli import beads_health
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_epic_run_beads_claims as claims
from hermes_cli import kanban_epic_run_beads_health as health
from hermes_cli import kanban_epic_runs as runs
from hermes_cli import kanban_run_admission as adm
from hermes_cli import kanban_run_cards as rc
from hermes_cli import kanban_run_store_outage as outage


def _find_bd():
    found = shutil.which("bd")
    if found:
        return found
    for candidate in ("/opt/homebrew/bin/bd", "/usr/local/bin/bd"):
        if os.access(candidate, os.X_OK):
            return candidate
    return None


BD = _find_bd()
pytestmark = pytest.mark.skipif(BD is None, reason="bd is not installed")
ACTOR = "epic-runner-actor"


class Sandbox:
    """A disposable HOME/TMPDIR holding one git repository with a Beads board."""

    def __init__(self, root: Path):
        self.root = root.resolve()
        home = self.root / "home"
        (home / ".config" / "bd").mkdir(parents=True)
        (home / ".config" / "bd" / "config.yaml").write_text(
            "metrics:\n  disabled: true\n  notice_shown: true\n", encoding="utf-8")
        (home / ".gitconfig").write_text(
            "[user]\n\tname = Test\n\temail = test@example.invalid\n[init]\n\tdefaultBranch = main\n",
            encoding="utf-8")
        path = os.pathsep.join([str(Path(BD).parent), "/usr/bin", "/bin", os.environ.get("PATH", "")])
        self.env = {"HOME": str(home), "TMPDIR": str(self.root), "GIT_CONFIG_NOSYSTEM": "1",
                    "BD_NON_INTERACTIVE": "1", "PATH": path}
        self.repo = self.root / "repo"
        self.run(["git", "init", "-q", str(self.repo)], self.root)
        self.run(["git", "commit", "-q", "--allow-empty", "-m", "init"], self.repo)
        self.bd("init", "--non-interactive", "--prefix", "out", "--skip-agents", "--skip-hooks")
        self.epic = self.create("the epic", "--type", "epic")
        # The bd Hermes runs: fails while the flag file exists, else the real bd.
        self.broken = self.root / "beads-unreadable"
        self.wrapper = self.root / "bin" / "bd"
        self.wrapper.parent.mkdir()
        self.wrapper.write_text(
            f'#!/bin/sh\nif [ -e "{self.broken}" ]; then\n'
            '  echo "Error: failed to open database: no beads database found" >&2\n  exit 1\nfi\n'
            f'exec "{BD}" "$@"\n', encoding="utf-8")
        self.wrapper.chmod(0o755)

    def run(self, argv, cwd, check=True):
        proc = subprocess.run(argv, cwd=cwd, env={**os.environ, **self.env}, capture_output=True,
                              text=True, timeout=180, stdin=subprocess.DEVNULL, check=False)
        if check and proc.returncode != 0:
            raise AssertionError(f"{argv} failed: {proc.stderr or proc.stdout}")
        return proc

    def bd(self, *args, check=True):
        return self.run([BD, *args], self.repo, check=check)

    def create(self, title: str, *extra: str) -> str:
        return self.bd("create", title, *extra, "--silent").stdout.strip().splitlines()[-1]

    def show(self, issue_id: str) -> dict:
        return json.loads(self.bd("show", issue_id, "--json").stdout)[0]

    def _hermes_bd(self, *args):
        return self.run([str(self.wrapper), *args], self.repo, check=False)

    def break_beads(self):
        self.broken.write_text("1", encoding="utf-8")
        assert self._hermes_bd("list", "--json").returncode != 0

    def restore_beads(self):
        self.broken.unlink(missing_ok=True)
        assert self._hermes_bd("list", "--json").returncode == 0


class Recorder:
    """A ``subprocess.run`` stand-in that records every bd argv."""

    def __init__(self):
        self.calls: list[list[str]] = []

    def __call__(self, argv, **kwargs):
        self.calls.append(list(argv))
        return subprocess.run(argv, check=False, **kwargs)

    def count(self, verb: str, issue_id: str = "", flag: str = "") -> int:
        return sum(1 for argv in self.calls if len(argv) > 1 and argv[1] == verb
                   and (not issue_id or issue_id in argv) and (not flag or flag in argv))


@pytest.fixture
def sandbox(tmp_path_factory):
    return Sandbox(tmp_path_factory.mktemp("beads-outage"))


@pytest.fixture
def board(tmp_path, monkeypatch, all_assignees_spawnable):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    for var in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_DB", "HERMES_KANBAN_RUN_ID", "HERMES_KANBAN_BOARD"):
        monkeypatch.delenv(var, raising=False)
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    # The real Beads checks: health (2.3), claims (2.6) and this bead's unknown-write check.
    # Route approval (6.1) is not about Beads, so it is left out.
    monkeypatch.setattr(adm, "_DEFAULT_CHECKS_INSTALLED", True)
    monkeypatch.setattr(adm, "_CHECKS", {})
    health.install_admission_check()
    claims.install_admission_checks()
    outage.install_admission_check()
    clock = {"now": int(time.time())}
    monkeypatch.setattr(runs, "_now", lambda: clock["now"])
    conn = kbc.connect()
    try:
        yield conn, clock
    finally:
        conn.close()
        for name in (health.PHASE_NAME, outage.PHASE_NAME, claims.PHASE_NAME):
            runs.unregister_run_phase(name)


def _executor(sandbox, rec, *, observe_writes=True):
    """The gateway's Beads health, store-outage, claim, close and filing wiring, on private
    registries, all running bd through ``rec``. ``observe_writes=False`` leaves out the close and
    filing observers (``observe_writes(executor)`` adds them later)."""
    registry, observers, targets = ActionKindRegistry(), ObserverRegistry(), ObserveTargets()
    # Called by bare name through PATH: the suite's live-system guard blocks any command line holding
    # both "hermes" (in pytest's tmp path) and "update".
    env = {**sandbox.env, "PATH": f"{sandbox.wrapper.parent}{os.pathsep}{sandbox.env['PATH']}"}
    opts = dict(bd="bd", env=env, runner=rec)

    def check(repo, **kw):
        return beads_health.check_beads_health(repo, **kw, **opts)

    gw_health.install(registry=registry, targets=targets, check=check)  # + the store-outage phase
    gw_claims.install(registry=registry, observers=observers, **opts)
    executor = EpicRunExecutor(lambda: ["default"], registry=registry, observers=observers,
                               connect=lambda _board: kbc.connect())
    executor.test_bd_opts = opts
    if observe_writes:
        observe_writes_now(executor)
    return executor


def observe_writes_now(executor):
    executor._observers.register("close", gw_close.make_observer(**executor.test_bd_opts))
    executor._observers.register("file", gw_discoveries.make_observer(**executor.test_bd_opts))


def _run(conn, sandbox, *, width=None):
    terms = {"beads": {"actor": ACTOR}}
    if width:
        terms["width_limit"] = width
    return runs.create_run(conn, epic_id=sandbox.epic, repo=str(sandbox.repo), terms=terms)


def _card(conn, run_id, issue, scope):
    with kb.write_txn(conn):
        conn.execute("INSERT INTO epic_run_requirements (run_id, issue_id, title, created_at, updated_at) "
                     "VALUES (?, ?, ?, 1, 1)", (run_id, issue, issue))
    adm.set_requirement_scope(conn, run_id, issue, [scope])
    return rc.create_run_card(conn, run_id=run_id, issue_id=issue, title=issue, assignee="alice")


def _tick(conn, spawned):
    kbd.dispatch_once(conn, spawn_fn=lambda task, workspace, board=None: spawned.append(task.id))


def _execute(executor):
    executor.poll_once()
    assert executor.wait_idle(timeout=180)


def _rejections(conn, task_id):
    return [json.loads(r[0]).get("admission") for r in conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'claim_rejected' ORDER BY id", (task_id,))]


def _events(conn, run_id, kind):
    return [json.loads(e["payload"] or "{}") for e in runs.list_events(conn, run_id) if e["kind"] == kind]


def _task(conn, task_id):
    return conn.execute("SELECT status, current_run_id FROM tasks WHERE id = ?", (task_id,)).fetchone()


def _settle(conn, executor, spawned, rounds=4):
    for _ in range(rounds):
        _tick(conn, spawned)
        _execute(executor)
    _tick(conn, spawned)


# --------------------------------------------------------------------------
# Acceptance
# --------------------------------------------------------------------------

def test_beads_unreadable_admits_nothing_keeps_running_cards_and_resumes_without_duplicates(board, sandbox):
    conn, clock = board
    rec = Recorder()
    executor = _executor(sandbox, rec)
    spawned: list = []
    try:
        issue_a, issue_b = sandbox.create("first issue"), sandbox.create("second issue")
        run_id = _run(conn, sandbox)
        card_a = _card(conn, run_id, issue_a, "src/a")
        _settle(conn, executor, spawned)  # healthy check, claim A, admit A
        assert spawned == [card_a]
        running = _task(conn, card_a)
        assert running["status"] == "running"

        # Beads becomes unreadable while A runs, and a second issue's card becomes ready.
        sandbox.break_beads()
        card_b = _card(conn, run_id, issue_b, "src/b")
        _tick(conn, spawned)  # B's claim is reserved
        _execute(executor)  # it cannot read Beads
        _tick(conn, spawned)  # the signal asks for a health check; nothing new is admitted
        assert [e["kind"] for e in _events(conn, run_id, outage.SIGNAL_EVENT)] == ["claim"]
        _execute(executor)  # the check fails
        _tick(conn, spawned)

        [opened] = _events(conn, run_id, outage.OUTAGE_EVENT)
        assert opened["store"] == "beads" and opened["outage_id"].startswith("beads-outage-")
        status = health.beads_health_status(conn, run_id)
        assert status["outage"]["outage_id"] == opened["outage_id"]
        assert "Beads is unavailable" in status["message"]
        refusal = adm.check_claim(conn, card_b)
        assert refusal.reason == adm.BEADS_UNAVAILABLE and "Beads is unavailable" in refusal.detail
        waiting = adm.parallelism_status(conn, run_id)["next_waiting"]
        assert waiting["task_id"] == card_b and waiting["reason"] == adm.BEADS_UNAVAILABLE
        assert adm.BEADS_UNAVAILABLE in _rejections(conn, card_b)

        # The outage goes on: re-checks back off, the same outage stays open, nothing is admitted.
        clock["now"] += outage.RECHECK_SECONDS + 1
        _settle(conn, executor, spawned, rounds=1)
        assert len(_events(conn, run_id, outage.OUTAGE_EVENT)) == 1
        assert [a["action_key"] for a in health._checks(conn, run_id)][-1].endswith(":outage")
        assert spawned == [card_a]
        # A kept running the whole time: same attempt, never reclaimed or respawned.
        assert dict(_task(conn, card_a)) == dict(running)

        # Beads comes back: the next re-check passes, the outage is recorded as recovered, and B
        # is claimed and admitted.
        sandbox.restore_beads()
        clock["now"] += outage.RECHECK_MAX_SECONDS + claims.CLAIM_RETRY_MAX_SECONDS
        _settle(conn, executor, spawned)
        [recovered] = _events(conn, run_id, outage.RECOVERED_EVENT)
        assert recovered["outage_id"] == opened["outage_id"]
        assert health.beads_health_status(conn, run_id)["state"] == "healthy"
        assert spawned == [card_a, card_b]
        assert dict(_task(conn, card_a)) == dict(running)

        # No duplicates: one card per issue, one claim per issue in Beads, one outage.
        for issue in (issue_a, issue_b):
            assert conn.execute("SELECT COUNT(*) FROM epic_run_requirements WHERE run_id = ? AND issue_id = ?",
                                (run_id, issue)).fetchone()[0] == 1
            assert rec.count("update", issue, "--claim") == 1
            assert sandbox.show(issue)["assignee"] == ACTOR
        assert len(_events(conn, run_id, outage.OUTAGE_EVENT)) == 1
        assert conn.execute("SELECT COUNT(*) FROM tasks").fetchone()[0] == 2
    finally:
        executor.shutdown(wait=True)


def test_a_retry_waits_for_a_fresh_beads_read_so_an_unnoticed_outage_admits_nothing(board, sandbox):
    """A confirmed claim covers one attempt: a retry re-reads the issue first, so a Beads outage
    nobody had noticed yet still admits nothing, and the claim is never made twice."""
    conn, clock = board
    rec = Recorder()
    executor = _executor(sandbox, rec)
    spawned: list = []
    try:
        issue = sandbox.create("retried issue")
        run_id = _run(conn, sandbox)
        card = _card(conn, run_id, issue, "src/r")
        _settle(conn, executor, spawned)
        assert spawned == [card]

        time.sleep(1.1)  # the attempt ends after the claim was confirmed
        assert kb.block_task(conn, card, reason="needs a retry")
        assert kb.unblock_task(conn, card)
        assert _task(conn, card)["status"] == "ready"
        assert claims.claim_state(conn, run_id, issue)["state"] == "reconfirm"

        sandbox.break_beads()
        clock["now"] = int(time.time()) + 1
        _settle(conn, executor, spawned)
        assert spawned == [card]  # not admitted on the old confirmation
        assert len(_events(conn, run_id, outage.OUTAGE_EVENT)) == 1
        assert adm.check_claim(conn, card).reason == adm.BEADS_UNAVAILABLE

        sandbox.restore_beads()
        clock["now"] += outage.RECHECK_MAX_SECONDS + claims.CLAIM_RETRY_MAX_SECONDS
        _settle(conn, executor, spawned)
        assert spawned == [card, card]
        assert len(_events(conn, run_id, outage.RECOVERED_EVENT)) == 1
        assert rec.count("update", issue, "--claim") == 1  # re-read by ID, never claimed again
    finally:
        executor.shutdown(wait=True)


@pytest.mark.parametrize("kind", ["close", "file"])
def test_an_unknown_beads_write_holds_new_work_and_settles_once_beads_is_back(board, sandbox, kind):
    """A write whose result is unknown refuses new run claims until the run has reconciled it, and
    the write is never done again: a close is not closed twice, a discovery is not filed twice."""
    conn, clock = board
    rec = Recorder()
    executor = _executor(sandbox, rec)
    spawned: list = []
    try:
        target, issue = sandbox.create("written before the crash"), sandbox.create("waiting issue")
        run_id = _run(conn, sandbox)
        _settle(conn, executor, spawned)  # the initial health check passes
        if kind == "close":
            key, inputs = f"close:issue:1:{target}", {"issue_id": target, "repo_path": str(sandbox.repo),
                                                       "actor": ACTOR, "reason": "done", "round": 1}
        else:
            did = f"{run_id}:h1:d1"
            key, inputs = f"file:discovery:1:{did}", {"discovery_id": did, "repo_path": str(sandbox.repo),
                                                       "actor": ACTOR, "title": "found", "round": 1}
        with kb.write_txn(conn):
            conn.execute("INSERT INTO epic_run_actions (run_id, action_key, kind, status, expected_head, inputs, "
                         "reserved_at) VALUES (?, ?, ?, 'reserved', NULL, ?, ?)",
                         (run_id, key, kind, runs._canonical(inputs), clock["now"]))
        # A previous process ran the write in Beads and died before recording it.
        [row] = runs.claim_actions(conn, executor_id="exec-dead", kinds=[kind])
        if kind == "close":
            sandbox.bd("close", target, "--reason", "done", "--actor", ACTOR)
        else:
            sandbox.create("found", "--labels", bdisc.DISCOVERY_LABEL, "--external-ref", bdisc.external_ref(did))
        card = _card(conn, run_id, issue, "src/w")
        sandbox.break_beads()

        assert row["id"] in runs.run_step(conn, startup=True).unknown
        refusal = adm.check_claim(conn, card)
        assert refusal is not None and refusal.reason in (adm.BEADS_UNAVAILABLE, adm.WRITE_UNKNOWN)
        _settle(conn, executor, spawned)
        assert spawned == []  # Beads unreadable and a write unknown: nothing is admitted
        assert [a["status"] for a in runs.list_actions(conn, run_id) if a["id"] == row["id"]] == ["unknown"]
        assert claims.claim_rounds(conn, run_id, issue) == []  # no new Beads write while it is unknown

        sandbox.restore_beads()
        clock["now"] += runs.OBSERVE_RETRY_MAX_SECONDS + outage.RECHECK_MAX_SECONDS
        _settle(conn, executor, spawned, rounds=5)
        [settled] = [a for a in runs.list_actions(conn, run_id) if a["id"] == row["id"]]
        assert settled["status"] == "accepted" and settled["outcome"] == "succeeded"
        assert spawned == [card]
        if kind == "close":
            assert rec.count("close", target) == 0 and sandbox.show(target)["status"] == "closed"
        else:
            assert rec.count("create") <= 1  # only the health probe may create; never the discovery
            found = [i for i in json.loads(sandbox.bd("list", "--all", "--label", bdisc.DISCOVERY_LABEL,
                                                      "--json").stdout)
                     if i.get("external_ref") == bdisc.external_ref(did)]
            assert len(found) == 1
    finally:
        executor.shutdown(wait=True)


def _unknown_write(conn, sandbox, run_id, kind, target, clock):
    """A Beads write that landed in Beads but whose acknowledgement was lost."""
    if kind == "close":
        key, inputs = f"close:issue:1:{target}", {"issue_id": target, "repo_path": str(sandbox.repo),
                                                   "actor": ACTOR, "reason": "done", "round": 1}
    else:
        key, inputs = f"file:discovery:1:{target}", {"discovery_id": target, "repo_path": str(sandbox.repo),
                                                      "actor": ACTOR, "title": "found", "round": 1}
    with kb.write_txn(conn):
        conn.execute("INSERT INTO epic_run_actions (run_id, action_key, kind, status, expected_head, inputs, "
                     "reserved_at) VALUES (?, ?, ?, 'reserved', NULL, ?, ?)",
                     (run_id, key, kind, runs._canonical(inputs), clock["now"]))
    [row] = runs.claim_actions(conn, executor_id="exec-lost", kinds=[kind])
    if kind == "close":
        sandbox.bd("close", target, "--reason", "done", "--actor", ACTOR)
    else:
        sandbox.create("found", "--labels", bdisc.DISCOVERY_LABEL, "--external-ref", bdisc.external_ref(target))
    assert runs.record_action_result(conn, row["id"], outcome="unknown", reason="acknowledgement lost",
                                     executor_id="exec-lost")
    return row["id"]


@pytest.mark.parametrize("kind", ["close", "file"])
def test_a_write_with_an_unknown_result_refuses_new_claims_until_the_run_has_reconciled_it(board, sandbox, kind):
    """Beads is readable, but one write's result is unknown: new run claims are refused with
    ``write_unknown`` and no new Beads write starts until an observation settles it, without redoing
    it."""
    conn, clock = board
    rec = Recorder()
    executor = _executor(sandbox, rec, observe_writes=False)  # observations stay pending at first
    spawned: list = []
    try:
        issue = sandbox.create("waiting issue")
        run_id = _run(conn, sandbox)
        _settle(conn, executor, spawned)  # the initial health check passes
        target = sandbox.create("closed before the ack was lost") if kind == "close" else f"{run_id}:h1:d1"
        action_id = _unknown_write(conn, sandbox, run_id, kind, target, clock)
        card = _card(conn, run_id, issue, "src/u")
        _settle(conn, executor, spawned)  # held unknown; a health check (it passes); observation pending
        assert health.beads_health_status(conn, run_id)["state"] == "healthy"
        assert [a["status"] for a in runs.list_actions(conn, run_id) if a["id"] == action_id] == ["unknown"]
        refusal = adm.check_claim(conn, card)
        assert refusal.reason == adm.WRITE_UNKNOWN and "is unknown" in refusal.detail
        assert claims.claim_rounds(conn, run_id, issue) == []  # the run reconciles before acting again
        assert spawned == [] and adm.WRITE_UNKNOWN in _rejections(conn, card)

        observe_writes_now(executor)
        clock["now"] += runs.OBSERVE_RETRY_MAX_SECONDS
        _settle(conn, executor, spawned, rounds=5)
        [settled] = [a for a in runs.list_actions(conn, run_id) if a["id"] == action_id]
        assert settled["status"] == "accepted" and settled["outcome"] == "succeeded"
        assert spawned == [card]
        if kind == "close":
            assert rec.count("close", target) == 0
        else:
            assert not any(len(a) > 1 and a[1] == "create" and bdisc.external_ref(target) in a for a in rec.calls)
    finally:
        executor.shutdown(wait=True)


def test_a_problem_found_before_beads_ever_worked_is_not_an_outage(board, sandbox):
    """Beads that never worked for the run (a setup problem the owner must fix) refuses work, but is
    not recorded as an outage and is not re-checked on a timer."""
    conn, clock = board
    rec = Recorder()
    executor = _executor(sandbox, rec)
    spawned: list = []
    try:
        sandbox.break_beads()
        run_id = _run(conn, sandbox)
        _settle(conn, executor, spawned)
        assert health.beads_health_status(conn, run_id)["state"] == "unhealthy"
        clock["now"] += outage.RECHECK_MAX_SECONDS * 2
        _settle(conn, executor, spawned)
        assert _events(conn, run_id, outage.OUTAGE_EVENT) == []
        assert len(health._checks(conn, run_id)) == 1
    finally:
        executor.shutdown(wait=True)
        sandbox.restore_beads()
