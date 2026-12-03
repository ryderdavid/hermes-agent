"""External-agent run cards dispatch to the Antigravity ACP adapter (hermes-agent-dkt.52).

Spec: beads-epic-runner, design Decision 15 ("Two lanes", "Antigravity through ACP"). A run card
whose confirmed route is in the external-agent lane is claimed as usual, then its attempt runs
``hermes_cli.kanban_acp_worker`` (an ``AcpRunAttempt`` in its checkout) instead of the host-tools
owner client, with the same claim binding, heartbeat, cancel, run handoff and runner commit.

``agy`` is the fake ACP server (tests/fixtures/fake_agy_acp.py, mode ``qualify``), which performs the
card body's actions itself under the real seal. Nothing here spawns the real ``agy`` or spends quota.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
import uuid

import pytest
import yaml

from agent.transports import antigravity_acp_seal as seal
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_epic_routes as registry
from hermes_cli import kanban_epic_run_routes as rr
from hermes_cli import kanban_epic_runs as runs
from hermes_cli import kanban_run_admission as adm
from hermes_cli import kanban_run_handoff as handoff
from hermes_cli.kanban_acp_worker import ACP_WORKER_MODULE, HOST_WORKER_MODULE
from hermes_cli.kanban_route_qualification_host import _host_processes, _kill
from hermes_cli.kanban_run_cards import create_run_card
from tests.agent._antigravity_fixtures import FAKE
from tests.hermes_cli.test_kanban_run_worker import _freeze, _restore_writable, make_repo

pytestmark = [pytest.mark.usefixtures("epic_beads_healthy"),
              pytest.mark.skipif(seal.available() is not None, reason="the agy acp seal needs macOS sandbox-exec")]

AGY = {"provider": "antigravity-acp", "model": "gemini-4-neon"}
CODEX = {"provider": "openai-codex", "model": "gpt-6.2-sol"}
RUN_ROUTES = {
    "agy-acp": {"provider": AGY["provider"], "lane": "external-agent", "adapter": "antigravity_acp",
                "approved": True, "endpoint": "acp://agy", "credential_sources": ["agy"], "vendor_cli": "agy",
                "plan_models": [AGY["model"]]},
    "codex": {"provider": CODEX["provider"], "lane": "host-tools", "adapter": "codex_responses",
              "api_mode": "codex_responses", "approved": True, "endpoint": "https://chatgpt.com/backend-api/codex",
              "credential_sources": ["hermes-auth-store"], "plan_models": [CODEX["model"]]},
}
RESOLVED = {
    AGY["provider"]: {"base_url": "acp://agy", "source": "agy"},
    CODEX["provider"]: {"base_url": "https://chatgpt.com/backend-api/codex", "source": "hermes-auth-store",
                        "api_mode": "codex_responses"},
}


class World:
    """A board with an open run (frozen snapshot), its routes in the confirmed terms, a signed-in
    private agy home and the fake ``agy``; one run card per test."""

    def __init__(self, tmp_path, monkeypatch):
        self.tmp, self.monkeypatch = tmp_path, monkeypatch
        self.home = tmp_path / ".hermes"
        self.home.mkdir()
        monkeypatch.setenv("HERMES_HOME", str(self.home))
        for var in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID", "HERMES_KANBAN_CLAIM_LOCK", "HERMES_KANBAN_DB",
                    "HERMES_KANBAN_BOARD", "HERMES_KANBAN_WORKSPACES_ROOT", "HERMES_EPIC_RUN_WORKER",
                    "HERMES_EPIC_RUN_BOUNDARY", "HERMES_EPIC_RUN_ATTEMPT_DIR"):
            monkeypatch.delenv(var, raising=False)
        self.agy_home = tmp_path / "agy-home"
        self.agy_home.mkdir()
        (self.agy_home / ".fake-signed-in").write_text("")
        shim = tmp_path / "agy"
        shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" -I "{FAKE}" --fake-mode qualify '
                        f'--fake-log "{self.agy_home}/fake.log" "$@"\n')
        shim.chmod(0o755)
        (self.home / "config.yaml").write_text(yaml.safe_dump({
            "kanban": {"run_routes": RUN_ROUTES, "run_worker": {"acp_home": str(self.agy_home)}},
            "delegation": {"external_workers": {"antigravity": {
                "command": str(shim), "startup_timeout_seconds": 30, "cancel_timeout_seconds": 3}}}}))
        kb._INITIALIZED_PATHS.clear()
        kb.init_db()
        self.conn = kbc.connect()
        # The route admission check runs for real: approved, in the plan, qualified, resolving as approved.
        from hermes_cli import kanban_route_versions as versions
        monkeypatch.setattr(versions, "_PROBE", lambda adapter, cli: versions.InstalledVersions(
            "1.0", cli, "1.5.21" if cli else None))
        monkeypatch.setattr(registry, "_RESOLVER", lambda provider, model: RESOLVED[provider])
        monkeypatch.setitem(adm._CHECKS, rr.CHECK_NAME, (rr.ROUTE_UNAVAILABLE, rr.admission_check))
        for route, spec in ((AGY, RUN_ROUTES["agy-acp"]), (CODEX, RUN_ROUTES["codex"])):
            registry.record_qualification(self.conn, provider=route["provider"], model=route["model"],
                                          lane=spec["lane"], adapter=spec["adapter"], adapter_version="1.0",
                                          vendor_cli=spec.get("vendor_cli"),
                                          vendor_cli_version="1.5.21" if spec.get("vendor_cli") else None,
                                          passed=True)
        # The tick's run step is driven by hand below (only the handoff phase), as in the handoff tests.
        monkeypatch.setattr(kbd, "_run_epic_run_step", lambda conn, startup=False: None)
        self.repo, base = make_repo(tmp_path)
        self.run_id, self.shot = _freeze(self.conn, self.home, self.repo, base)
        self.executors = []
        self.task_id = None

    def card(self, route, body):
        terms = json.loads(runs.get_run(self.conn, self.run_id)["terms"] or "{}")
        terms.update(routes={"default": route}, required=[{"issue_id": "ep-1.1", "route": route}])
        with kb.write_txn(self.conn):
            self.conn.execute("UPDATE epic_runs SET terms = ? WHERE id = ?", (json.dumps(terms), self.run_id))
            self.conn.execute("INSERT INTO epic_run_requirements (run_id, issue_id, created_at, updated_at) "
                              "VALUES (?, 'ep-1.1', 0, 0)", (self.run_id,))
        self.task_id = create_run_card(self.conn, run_id=self.run_id, issue_id="ep-1.1", title="ep-1.1", body=body,
                                       assignee="default", workspace_kind="worktree", workspace_path=str(self.repo))
        return self.task_id

    def task(self):
        return kb.get_task(self.conn, self.task_id)

    def events(self, kind):
        return [json.loads(r[0]) if r[0] else None for r in self.conn.execute(
            "SELECT payload FROM task_events WHERE task_id = ? AND kind = ? ORDER BY id", (self.task_id, kind))]

    def worker(self):
        """The attempt's worker PID and its spawn fingerprint, as the dispatcher recorded them."""
        row = self.conn.execute("SELECT worker_pid, worker_started_at FROM tasks WHERE id = ?",
                                (self.task_id,)).fetchone()
        return row["worker_pid"], row["worker_started_at"]

    def wait_worker_exit(self, pid, started_at, timeout=90):
        deadline = time.monotonic() + timeout
        while kbd._worker_alive(pid, started_at) and time.monotonic() < deadline:
            time.sleep(0.2)
        assert not kbd._worker_alive(pid, started_at), "the external-agent worker did not exit"

    def drive(self, rounds=3):
        """Run step, executor, run step: the gateway's tick-then-poll loop (handoff phase only)."""
        from gateway.epic_run_executor import EpicRunExecutor
        ex = EpicRunExecutor(lambda: [kb.DEFAULT_BOARD])
        self.executors.append(ex)
        for _ in range(rounds):
            runs.run_step(self.conn)
            ex.poll_once()
            assert ex.wait_idle(30)
        runs.run_step(self.conn)

    def git(self, cwd, *args):
        return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True,
                              check=True).stdout.strip()

    def close(self):
        for ex in self.executors:
            ex.shutdown(wait=True)
        self.conn.close()
        _restore_writable(self.shot.path)


@pytest.fixture
def world(tmp_path, monkeypatch, all_assignees_spawnable):
    saved_phases, saved_rules = dict(runs._PHASES), dict(runs._ACTION_RULES)
    handoff.install()
    w = World(tmp_path, monkeypatch)
    try:
        yield w
    finally:
        w.close()
        runs._PHASES.clear()
        runs._PHASES.update(saved_phases)
        runs._ACTION_RULES.clear()
        runs._ACTION_RULES.update(saved_rules)


# --- Acceptance: an external-agent run card runs through the adapter, hands off, and is committed ---

def test_an_external_agent_run_card_runs_through_the_adapter_hands_off_and_the_runner_commits(world):
    world.card(AGY, "RUN: echo feature > feature.txt\n"
                    'MCP: epic_run_handoff {"summary": "added feature.txt"}\n')
    result = kbd.dispatch_once(world.conn)
    assert [t for t, _, _ in result.spawned] == [world.task_id], result
    task = world.task()
    checkout = task.workspace_path
    assert rr.attempt_route(world.conn, task.current_run_id) == {**AGY, "lane": "external-agent",
                                                                 "adapter": "antigravity_acp"}
    world.wait_worker_exit(*world.worker())

    # The dispatcher's worker PID ran the adapter: agy started in the attempt's checkout, sealed,
    # with the private home, and the card's body as its prompt.
    from tests.agent._antigravity_fixtures import read_log
    log = read_log(world.agy_home / "fake.log")
    spawn = next(e for e in log if e["event"] == "spawn")
    assert spawn["cwd"] == checkout or spawn["cwd"].endswith(checkout.lstrip("/"))
    assert spawn["env"]["HOME"].endswith("agy-home")
    result_events = world.events("worker_result")
    assert result_events == [{"pid": task.worker_pid, "claim_lock": task.claim_lock, "exit_code": 0,
                              "last_output": result_events[0]["last_output"], "lane": "external-agent"}]
    assert "MCP epic_run_handoff -> ok" in result_events[0]["last_output"]
    assert world.events("heartbeat"), "the worker heartbeat its claim"
    # The handoff was saved on the board, bound to this attempt; the worker never committed.
    [req] = handoff.list_handoffs(world.conn, task_id=world.task_id)
    assert (req["status"], req["attempt_run_id"], req["claim_lock"]) == ("requested", task.current_run_id,
                                                                        task.claim_lock)
    base_head = world.git(checkout, "rev-parse", "HEAD")
    assert world.git(checkout, "status", "--porcelain") == "?? feature.txt"

    # The runner commits, once, and stamps the card for review.
    world.drive()
    row = handoff.get_handoff(world.conn, req["handoff_id"])
    head = world.git(checkout, "rev-parse", "HEAD")
    assert row["status"] == handoff.STAMPED and row["candidate_commit"] == head != base_head
    assert world.git(checkout, "rev-list", "--count", f"{base_head}..HEAD") == "1"
    assert world.git(checkout, "show", "--name-only", "--format=", "HEAD") == "feature.txt"
    assert world.task().status == "review"
    assert world.events("crashed") == [] and world.task().consecutive_failures == 0


@pytest.mark.live_system_guard_bypass  # the tool's processes are reparented out of the test subtree
def test_cancelling_an_external_agent_run_card_kills_the_whole_tree(world):
    tag = f"8{uuid.uuid4().int % 100000:05d}"
    world.card(AGY, f"BG: sleep {tag} & sleep {tag} & wait\nWAIT_CANCEL\n")
    kbd.dispatch_once(world.conn)
    task = world.task()
    try:
        deadline = time.monotonic() + 60
        while len(_host_processes(f"sleep {tag}")) < 2 and time.monotonic() < deadline:
            time.sleep(0.2)
        assert len(_host_processes(f"sleep {tag}")) >= 2, "agy's background tree did not start"
        agy = [p for p in _host_processes(str(FAKE)) if p.pid != task.worker_pid]
        assert agy, "agy is not running"

        # The operator's cancel: a durable stop, then SIGTERM to the attempt's worker PID.
        worker = world.worker()
        assert kb.reclaim_task(world.conn, world.task_id, reason="operator stop")
        world.wait_worker_exit(*worker, timeout=15)
        deadline = time.monotonic() + 10
        while (_host_processes(f"sleep {tag}") or any(p.is_running() and p.status() != "zombie" for p in agy)) \
                and time.monotonic() < deadline:
            time.sleep(0.2)
        assert _host_processes(f"sleep {tag}") == []
        assert not any(p.is_running() and p.status() != "zombie" for p in agy)
        reclaimed = world.events("reclaimed")[-1]
        assert reclaimed["terminated"] is True and reclaimed["sigkill"] is False  # it exited on SIGTERM
        assert world.task().status == "blocked"
        assert handoff.list_handoffs(world.conn, task_id=world.task_id) == []
    finally:
        _kill(_host_processes(f"sleep {tag}"))


def test_an_unsigned_private_home_ends_the_attempt_as_a_sign_in_outage(world):
    (world.agy_home / ".fake-signed-in").unlink()
    world.card(AGY, "RUN: echo x > x.txt\n")
    kbd.dispatch_once(world.conn)
    world.wait_worker_exit(*world.worker())
    [result] = world.events("worker_result")
    assert result["exit_code"] == 1 and "acp --login" in result["last_output"]
    [outage] = world.events("provider_outage")
    assert outage["outage_id"] and "antigravity_auth" in outage["evidence"]


# --- Acceptance: a host-tools card is unchanged ------------------------------------------------

def test_a_host_tools_run_card_still_spawns_the_owner_client(world, monkeypatch):
    spawned = []

    def capture(task, command):
        spawned.append(command)
        return [sys.executable, "-c", "pass"]
    monkeypatch.setattr(kbd, "_restart_safe_worker_argv", capture)
    world.card(CODEX, "do the work\n")
    result = kbd.dispatch_once(world.conn)
    assert [t for t, _, _ in result.spawned] == [world.task_id]
    task = world.task()
    assert rr.attempt_route(world.conn, task.current_run_id)["lane"] == "host-tools"
    assert spawned == [[sys.executable, "-m", HOST_WORKER_MODULE]]
    assert (task.provider_override, task.model_override) == (CODEX["provider"], CODEX["model"])


def test_the_worker_module_follows_the_attempts_lane(world):
    world.card(AGY, "x\n")
    task = kb.claim_task(world.conn, world.task_id)
    assert kbd._worker_argv(task, "default", None) == [sys.executable, "-m", ACP_WORKER_MODULE]
    # An ordinary card (no run, no route) and an unclaimed card keep the owner client.
    ordinary = kb.create_task(world.conn, title="plain", assignee="default")
    plain = kb.claim_task(world.conn, ordinary)
    assert kbd._worker_argv(plain, "default", None) == [sys.executable, "-m", HOST_WORKER_MODULE]
    assert kbd._worker_argv(kb.get_task(world.conn, kb.create_task(world.conn, title="u")), "default", None) \
        == [sys.executable, "-m", HOST_WORKER_MODULE]
