"""Delivery against the real practice staging target (hermes-agent-dkt.25, task 4.4).

Opt-in: set ``HERMES_EPIC_STAGING_REPO`` to the practice target's repository (the one whose README
documents ``bin/deploy <sha> --op <id>``). It starts and stops that service on 127.0.0.1:18765 and
ends with ``bin/stop``. ``scripts/run_tests.sh`` clears the environment, so it skips there; run it
with the test interpreter directly and the variable set.

The run's repository is a disposable clone of the target's repository, with the verification
world's base commit on top; the fork is a local bare repository and ``gh`` is a fake. The deployer
fetches the integrated SHA from the clone into the target's repository (objects only: no ref, no
commit on its branches) and deploys it under the action's operation ID.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from gateway import epic_run_adapters as adapters_mod
from gateway import epic_run_delivery as gwd
from hermes_cli import kanban_epic_runs as runs
from hermes_cli import kanban_run_delivery as rd
from tests.hermes_cli import test_kanban_run_delivery as _delivery
from tests.hermes_cli import test_kanban_run_verify as _verify_tests
from tests.hermes_cli.test_kanban_run_delivery import CHECKOUT
from tests.hermes_cli.test_kanban_run_integrate import FEATURE
from tests.hermes_cli.test_kanban_run_publish_deploy import STAGING, TARGET, PublishWorld, Real, gh_state
from tests.hermes_cli.test_kanban_run_worker import _git

STAGING_REPO = os.environ.get("HERMES_EPIC_STAGING_REPO", "")
pytestmark = [
    pytest.mark.usefixtures("epic_beads_healthy"),
    pytest.mark.skipif(not (STAGING_REPO and (Path(STAGING_REPO) / "bin" / "deploy").is_file()),
                       reason="set HERMES_EPIC_STAGING_REPO to the practice staging repository"),
]
conn, kanban_home, installed = _delivery.conn, _delivery.kanban_home, _delivery.installed  # shared fixtures

VERSION_PROBE = {"id": "ep-1.1#c4", "text": "the service reports the revision",
                 "probe": {"check": "GET /version", "expected": "the integrated SHA", "where": "staging",
                           "command": 'curl -fsS http://127.0.0.1:18765/version | grep -q "$HERMES_STAGING_SHA"'}}


def staging_clone_repo(root: Path) -> tuple[Path, str]:
    """``make_verify_repo``, but on a disposable clone of the practice target's repository, so the
    integrated revision is one the target can build and serve."""
    repo = root / "repo"
    _git(root, "clone", "-q", "--no-local", STAGING_REPO, str(repo))
    _git(repo, "remote", "remove", "origin")  # never the real target: the run's fork is added later
    _git(repo, "checkout", "-q", "-B", "main")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "config", "user.email", "test@example.invalid")
    (repo / "scripts").mkdir()
    (repo / "tests").mkdir()
    (repo / "scripts" / "check.sh").write_text('set -e\nfor t in tests/*.sh; do sh "$t"; done\necho checks-ok\n')
    (repo / "tests" / "test_base.sh").write_text("echo base-ok\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    base = _git(repo, "rev-parse", "HEAD").strip()
    (repo / "openspec" / "changes" / "demo").mkdir(parents=True)
    (repo / "openspec" / "changes" / "demo" / "design.md").write_text("# untracked design\n")
    return repo, base


def _stop():
    subprocess.run([str(Path(STAGING_REPO) / "bin" / "stop")], capture_output=True, text=True, timeout=60, check=False)


@pytest.fixture
def world(conn, kanban_home, tmp_path, monkeypatch):
    monkeypatch.setattr(_verify_tests, "make_verify_repo", staging_clone_repo)
    main_before = _git(Path(STAGING_REPO), "rev-parse", "refs/heads/main").strip()
    w = PublishWorld(conn, kanban_home, tmp_path, monkeypatch)
    try:
        yield w
    finally:
        w.close()
        _stop()
        assert _git(Path(STAGING_REPO), "rev-parse", "refs/heads/main").strip() == main_before


def _op_record(token: str) -> dict:
    return json.loads((Path(STAGING_REPO) / "state" / "ops" / f"{token}.json").read_text())


def _has(sha: str) -> bool:
    return subprocess.run(["git", "-C", STAGING_REPO, "cat-file", "-e", f"{sha}^{{commit}}"],
                          capture_output=True, check=False).returncode == 0


def test_granted_delivery_on_the_practice_target(world, tmp_path):
    real = Real(world, tmp_path, target_path=STAGING_REPO)
    world.set_terms(grant=True, criteria=(CHECKOUT, STAGING, VERSION_PROBE), identity=str(real.fork))
    world.hand_off(FEATURE, rounds=7)
    head = world.head()

    (deploy,) = world.actions("deploy")
    op = runs.operation_id(world.run_id, deploy["action_key"])
    token = adapters_mod.command_operation_id(op)
    record = _op_record(token)
    assert (record["sha"], record["status"], record["running_revision"]) == (head, "succeeded", head)
    assert _has(head)  # fetched from the run's repository into the target's
    (smoke,) = world.actions("smoke")
    assert {p["criterion_id"]: p["passed"] for p in runs.action_result(smoke)["probes"]} == {
        "staging:health": True, "staging:smoke": True, "ep-1.1#c2": True, "ep-1.1#c4": True}
    assert world.run()["status"] == rd.DELIVERED
    (receipt,) = world.messages("receipt")
    assert gh_state(real.gh_state)["prs"][0]["url"] in receipt["body"] and token in receipt["body"]
    assert f"Staging {TARGET} runs {head}" in receipt["body"]

    # The target never redeploys a repeated operation ID, and refuses it for another revision.
    request = gwd.DeployRequest(run_id=world.run_id, operation_id=op, sha=head, staging_target=TARGET,
                                repo=str(world.repo))
    again = real.deployer.deploy(request)
    assert (again.deployed_revision, again.repeated) == (head, True)
    with pytest.raises(gwd.DeliveryFailed, match="exited 2"):
        real.deployer.deploy(gwd.DeployRequest(run_id=world.run_id, operation_id=op, sha=world.base,
                                               staging_target=TARGET, repo=str(world.repo)))
    # An unknown deploy is settled by the revision staging reports, without deploying again.
    assert real.deployer.observe(request).deployed_revision == head
    assert _op_record(token)["attempts"] == 1


def test_a_forced_smoke_failure_on_the_practice_target_names_the_running_revision(world, tmp_path):
    real = Real(world, tmp_path, target_path=STAGING_REPO, smoke="bin/smoke " + "0" * 40)
    world.set_terms(grant=True, criteria=(CHECKOUT, STAGING), identity=str(real.fork))
    world.hand_off(FEATURE, rounds=7)
    head = world.head()

    (smoke,) = world.actions("smoke")
    result = runs.action_result(smoke)
    smoke_probe = next(p for p in result["probes"] if p["criterion_id"] == "staging:smoke")
    assert result["revision"] == head and smoke_probe["passed"] is False and "smoke FAILED" in smoke_probe["detail"]
    run = world.run()
    assert (run["status"], run["ended_at"]) == ("active", None)
    (message,) = [m for m in world.messages("blocker") if "smoke_failed" in m["message_id"]]
    assert f"staging is running {head}" in message["body"] and "Delivery stays open" in message["body"]
    assert world.messages("receipt") == []
