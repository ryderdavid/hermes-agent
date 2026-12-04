"""Run verification in a sealed container against real Docker (hermes-agent-dkt.18).

A candidate's own test looks for the credentials and the board this host process holds, and finds
neither; a failing candidate returns to ready with its check named. The Docker host, image and
clone root come from ``kanban.run_verify`` in the test's ``config.yaml``, not this process's env.

Opt-in: needs a Docker daemon and a folder the Docker VM shares with this host::

    HERMES_RUN_VERIFY_DOCKER_ROOT=$HOME/Code/some-shared-scratch \\
    HERMES_RUN_VERIFY_DOCKER_HOST=unix://$HOME/.colima/epic-runner/docker.sock \\
    HERMES_RUN_VERIFY_DOCKER_IMAGE=hermes-run-worker:local \\
    scripts/run_tests.sh -m integration tests/integration/test_run_verify_container.py

The image needs bash and git.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration

ROOT = os.environ.get("HERMES_RUN_VERIFY_DOCKER_ROOT")
IMAGE = os.environ.get("HERMES_RUN_VERIFY_DOCKER_IMAGE", "hermes-run-worker:local")
DOCKER_HOST = os.environ.get("HERMES_RUN_VERIFY_DOCKER_HOST") or os.environ.get("DOCKER_HOST", "")
SECRETS = {"OPENAI_API_KEY": "sk-test-not-a-real-key", "GITHUB_TOKEN": "ghp-test-not-a-real-token"}


@pytest.fixture(autouse=True)
def _beads_healthy(monkeypatch):
    """These tests are not about Beads health: treat every run's Beads as healthy.
    (The real hook refuses a run card until its run has a healthy Beads check.)"""
    from hermes_cli import kanban_run_admission as _adm
    monkeypatch.setattr(_adm, "_DEFAULT_CHECKS_INSTALLED", True)
    monkeypatch.setitem(_adm._CHECKS, "beads_health", (_adm.BEADS_UNAVAILABLE, lambda conn, member: None))


def _docker_ok() -> bool:
    env = {**os.environ, **({"DOCKER_HOST": DOCKER_HOST} if DOCKER_HOST else {})}
    try:
        return subprocess.run(["docker", "image", "inspect", IMAGE], capture_output=True, env=env,
                              timeout=30, check=False).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


if not ROOT or not _docker_ok():
    pytest.skip("set HERMES_RUN_VERIFY_DOCKER_ROOT (a folder shared with the Docker VM), "
                f"HERMES_RUN_VERIFY_DOCKER_HOST and build {IMAGE} to run the sealed verification checks",
                allow_module_level=True)


def leak_test(board: Path, home: Path) -> str:
    """A candidate test that fails if it can see a credential, the board, the network or write Git."""
    return f"""found=""
for v in OPENAI_API_KEY GITHUB_TOKEN HERMES_KANBAN_DB HERMES_HOME; do
  eval "val=\\${{$v:-}}"; [ -n "$val" ] && found="$found env:$v"
done
env | grep -q -e sk-test-not-a-real-key -e ghp-test-not-a-real-token && found="$found secret-value"
[ -e "{board}" ] && found="$found board-file"
[ -e "{home}" ] && found="$found board-folder"
for n in /sys/class/net/*; do [ "$(basename "$n")" = lo ] || found="$found network:$(basename "$n")"; done
(echo x >> .git/config) 2>/dev/null && found="$found git-writable"
if [ -n "$found" ]; then echo "LEAK:$found"; exit 1; fi
echo "LEAK-CHECK: no credential, no board, no network, read-only git"
"""


@pytest.fixture
def world(monkeypatch):
    from hermes_cli import kanban_db as kb
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli import kanban_epic_runs as runs
    from hermes_cli import kanban_run_handoff as handoff
    from hermes_cli import kanban_run_verify as rv
    from tests.hermes_cli.test_kanban_run_verify import VerifyWorld

    base_dir = Path(ROOT) / f"rv-{uuid.uuid4().hex[:8]}"
    home = base_dir / "hermes-home"
    home.mkdir(parents=True)
    (home / "config.yaml").write_text(json.dumps({"kanban": {"run_verify": {
        "docker_host": DOCKER_HOST, "image": IMAGE, "root": str(base_dir / "verify")}}}))
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.delenv("DOCKER_HOST", raising=False)  # the daemon comes from config.yaml
    for var in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_RUN_ID", "HERMES_KANBAN_CLAIM_LOCK", "HERMES_KANBAN_DB",
                "HERMES_EPIC_RUN_WORKER", "HERMES_EPIC_RUN_BOUNDARY", "HERMES_EPIC_RUN_ATTEMPT_DIR"):
        monkeypatch.delenv(var, raising=False)
    kb.init_db()
    saved_phases, saved_rules = dict(runs._PHASES), dict(runs._ACTION_RULES)
    handoff.install()
    rv.install()
    conn = kbc.connect()
    w = VerifyWorld(conn, home, base_dir, monkeypatch)
    w.board = kb.kanban_db_path()
    # Credentials and the board path this host process holds: none may reach the candidate.
    for key, value in SECRETS.items():
        monkeypatch.setenv(key, value)
    try:
        yield w
    finally:
        w.close()
        conn.close()
        runs._PHASES.clear()
        runs._PHASES.update(saved_phases)
        runs._ACTION_RULES.clear()
        runs._ACTION_RULES.update(saved_rules)
        subprocess.run(["chmod", "-R", "u+rwX", str(base_dir)], check=False)  # the sealed snapshot
        shutil.rmtree(base_dir, ignore_errors=True)


def test_a_candidate_test_looking_for_credentials_or_the_board_finds_neither(world):
    from hermes_cli import kanban_run_handoff as handoff
    script = leak_test(world.board, world.home)
    # Control: on this host, with the attempt's worker env, the same test finds both.
    host = subprocess.run(["sh", "-c", script], cwd=world.checkout, capture_output=True, text=True,
                          env={**os.environ, "HERMES_KANBAN_DB": str(world.board)}, check=False)
    assert host.returncode == 1 and "env:OPENAI_API_KEY" in host.stdout and "board-file" in host.stdout, host.stdout

    handoff_id = world.hand_off({"feature.txt": "x\n", "tests/test_leak.sh": script}, rounds=5)
    row = world.row(handoff_id)
    verdict = json.loads(row["verdict"] or "{}")
    assert row["status"] == handoff.ACCEPTED, (row["reason"], verdict)
    check = verdict["outputs"]["check `sh scripts/check.sh`"]["output_tail"]
    assert "LEAK-CHECK: no credential, no board, no network, read-only git" in check, check
    assert "LEAK:" not in check
    assert (verdict["candidate_sha"], verdict["expected_base"], verdict["probe_digest"]) == (
        row["candidate_commit"], world.base, world.shot.digest)
    assert verdict["context"] == "sealed-container" and verdict["image"] == IMAGE
    assert not any((world.home.parent / "verify").iterdir())  # the clone is gone


def test_a_failing_handoff_returns_to_ready_with_the_check_named(world):
    from hermes_cli import kanban_run_handoff as handoff
    handoff_id = world.hand_off({"feature.txt": "x\n", "tests/test_bad.sh": "echo boom; exit 4\n"}, rounds=5)
    row = world.row(handoff_id)
    assert (row["status"], row["reason"]) == (handoff.REJECTED, "check `sh scripts/check.sh` failed (exit 4)")
    assert world.task().status == "ready"
    assert "boom" in json.loads(row["verdict"])["outputs"]["check `sh scripts/check.sh`"]["output_tail"]


def test_no_container_is_left_behind(world):
    world.hand_off({"feature.txt": "x\n"}, rounds=5)
    env = {**os.environ, "DOCKER_HOST": DOCKER_HOST}
    left = subprocess.run(["docker", "ps", "-aq", "--filter", "label=hermes-run-verify"], env=env,
                          capture_output=True, text=True, check=True).stdout.split()
    assert left == []
