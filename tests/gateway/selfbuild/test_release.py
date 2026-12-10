"""Owner actions on the main channel: promote and rollback, and what a restart leaves behind."""

import json

import pytest

from gateway.selfbuild.service import SelfBuildError
from gateway.selfbuild.settings import RELEASE_CERT_SHA256
from gateway.selfbuild.store import PROCESS_TOKEN
from tests.gateway.selfbuild.conftest import RELEASE_PACKAGE

FIX = {"write": {"feature.txt": "fixed\n"}, "summary": "- The picker keeps its rows."}


def _ready(world, text="@Hermes app: the model picker flickers"):
    world.plan(FIX)
    run = world.service.start(text)
    assert run["state"] == "ready"
    return run


def test_promote_app_releases_a_signed_build_on_main(world):
    run = _ready(world)
    dev_build = run["build"]
    main_before = world.git(world.app, "rev-parse", "main")

    promoted = world.service.promote(run["id"])

    assert promoted["state"] == "promoted" and promoted["error"] is None
    build = promoted["build"]
    assert (build["id"], build["channel"], build["version"], build["tag"]) == (
        "app-stable-3.0.0-compose.13", "stable", "3.0.0-compose.13", "v3.0.0-compose.13")
    assert build["apk"]["package"] == RELEASE_PACKAGE and build["notes"] == dev_build["notes"]
    # main: a merge commit for the dev tag, then the version bump; the tag is on its tip.
    head = world.git(world.app, "rev-parse", "main")
    assert head == build["commit"] == world.git(world.app, "rev-parse", "v3.0.0-compose.13^{commit}")
    subjects = world.git(world.app, "log", "--format=%s", f"{main_before}..main").splitlines()
    assert subjects[0] == "chore(compose): version 3.0.0-compose.13"
    assert "Merge selfbuild/hc-t1: The model picker flickers (hc-t1)" in subjects
    assert len(world.git(world.app, "rev-list", "--merges", f"{main_before}..main").splitlines()) == 1
    gradle = (world.app / "app/build.gradle.kts").read_text()
    assert "versionCode = 13" in gradle and 'versionName = "3.0.0-compose.13"' in gradle
    assert (world.app / "feature.txt").read_text() == "fixed\n"  # the main checkout moved with its branch
    assert world.git(world.app, "status", "--porcelain") == ""
    released = world.tmp / "releases" / "hermes-compose-3.0.0-compose.13.apk"
    assert json.loads(released.read_text())["cert"] == RELEASE_CERT_SHA256
    channels = world.service.list()["channels"]
    assert channels["app"]["stable"] == {"current": build, "previous": None}
    assert channels["app"]["dev"]["current"] == dev_build
    assert world.service.apk_path(build["id"]).is_file()
    close = world.bd.of("close")[0]
    assert close[1] == "hc-t1" and f"spec: none - self-build run {run['id']}" in close[3]
    assert not (world.app / ".worktrees" / "sb-promote-hc-t1").exists()


def test_promote_refuses_a_release_signed_with_another_key(world):
    run = _ready(world)
    before = world.service.store.channels_bytes()
    main_before = world.git(world.app, "rev-parse", "main")
    app = {**world.raw["repos"]["app"], "release_cert_sha256": "00" * 32}
    service = world.build(settings={**world.raw, "repos": {**world.raw["repos"], "app": app}})

    failed = service.promote(run["id"])

    assert failed["state"] == "failed" and failed["error"]["phase"] == "promoting"
    assert "not signed with the release key" in failed["error"]["summary"]
    assert failed["build"]["channel"] == "dev" and "promote" in failed["actions"]
    assert world.git(world.app, "rev-parse", "main") == main_before
    assert "v3.0.0-compose.13" not in world.git(world.app, "tag")
    assert service.store.channels_bytes() == before and not world.bd.of("close")
    # Fixed config: the owner promotes the same dev build again, without a new agent run.
    assert world.service.promote(run["id"])["state"] == "promoted"


def test_promote_takes_in_a_main_that_moved_and_refuses_runs_that_are_not_ready(world):
    world.plan({"write": {"bad.txt": "x"}, "summary": "- a"}, {"summary": "- b"})
    failed = world.service.start("@Hermes app: never ready")
    with pytest.raises(SelfBuildError):
        world.service.promote(failed["id"])
    run = _ready(world, "@Hermes app: second request")
    (world.app / "other.txt").write_text("someone else's work\n")
    world.git(world.app, "add", "-A")
    world.git(world.app, "commit", "-q", "-m", "unrelated")
    moved = world.git(world.app, "rev-parse", "main")
    promoted = world.service.promote(run["id"])
    assert promoted["state"] == "promoted"
    assert world.git(world.app, "merge-base", "--is-ancestor", moved, "main") == ""


def test_stable_app_rollback_rolls_forward(world):
    run = _ready(world)
    promoted = world.service.promote(run["id"])
    assert "rollback" in promoted["actions"]

    result = world.service.rollback("app", "stable")

    back = world.service.get(run["id"])
    assert back["state"] == "rolled_back" and result["run"]["id"] == run["id"]
    stable = world.service.list()["channels"]["app"]["stable"]
    assert stable["current"]["version"] == "3.0.0-compose.14" and stable["current"]["tag"] == "v3.0.0-compose.14"
    assert stable["previous"]["id"] == promoted["build"]["id"]
    assert not (world.app / "feature.txt").exists()  # the change is gone from main, by a revert
    assert "versionCode = 14" in (world.app / "app/build.gradle.kts").read_text()
    assert world.git(world.app, "log", "-2", "--format=%s", "main").splitlines()[1].startswith("Revert")


def test_promote_gateway_deploys_detached_and_finishes_after_the_restart(world):
    world.plan(FIX)
    run = world.service.start("@Hermes gateway: cron jobs run twice after a restart")
    tip = world.git(world.gateway, "rev-parse", "local/epic-runner")

    promoting = world.service.promote(run["id"])

    assert promoting["state"] == "promoting" and promoting["actions"] == []
    launch = world.launched[0]
    sha = launch.command.split()[-1]
    assert launch.command == f"deploy-live {sha}"
    assert world.git(world.gateway, "rev-parse", f"{sha}^2") == run["build"]["commit"]  # a merge of the dev tag
    assert world.git(world.gateway, "rev-parse", "local/epic-runner") == tip  # unmoved until live is healthy
    live_tags = [t for t in world.git(world.gateway, "tag").splitlines() if t.startswith("live/")]
    assert any(t.endswith("-hermes-agent-t1") for t in live_tags)

    # "After the restart": a new service object on the same home, the deploy script exited 0.
    launch.exit_file.write_text("0")
    restarted = world.build()
    assert restarted.recover() == []
    done = restarted.get(run["id"])
    assert done["state"] == "promoted" and done["build"]["channel"] == "stable" and done["build"]["commit"] == sha
    assert world.git(world.gateway, "rev-parse", "local/epic-runner") == sha
    stable = restarted.list()["channels"]["gateway"]["stable"]
    assert stable["current"]["commit"] == sha and stable["previous"]["commit"] == tip
    assert world.bd.of("close")[0][1] == "hermes-agent-t1"

    # Rollback: the live deploy command gets the previous commit; channels swap when it is healthy.
    result = restarted.rollback("gateway", "stable")
    assert result["run"]["state"] == "promoted" and world.launched[1].command == f"deploy-live {tip}"
    world.launched[1].exit_file.write_text("0")
    assert restarted.finish_pending() == 0
    assert restarted.get(run["id"])["state"] == "rolled_back"
    assert restarted.list()["channels"]["gateway"]["stable"]["current"]["commit"] == tip
    assert not (world.gateway / "feature.txt").exists()  # reverted on the release branch too


def test_failed_live_deploy_fails_the_run_and_moves_nothing(world):
    world.plan(FIX)
    run = world.service.start("@Hermes gateway: cron jobs run twice after a restart")
    tip = world.git(world.gateway, "rev-parse", "local/epic-runner")
    world.service.promote(run["id"])
    stable_before = world.service.list()["channels"]["gateway"]["stable"]
    world.launched[0].log_file.write_text("HEALTH FAILED, rolling back\nROLLED BACK\n")
    world.launched[0].exit_file.write_text("1")

    assert world.build().recover() == []

    failed = world.service.get(run["id"])
    assert failed["state"] == "failed" and failed["error"]["phase"] == "promoting"
    assert "live was rolled back" in failed["error"]["summary"] and "HEALTH FAILED" in failed["error"]["log_tail"]
    assert world.git(world.gateway, "rev-parse", "local/epic-runner") == tip
    assert world.service.list()["channels"]["gateway"]["stable"] == stable_before
    assert not world.bd.of("close")


def test_gateway_promote_that_fails_its_checks_never_reaches_the_deploy(world):
    world.plan(FIX)
    run = world.service.start("@Hermes gateway: cron jobs run twice after a restart")
    (world.gateway / "bad.txt").write_text("x")
    world.git(world.gateway, "add", "-A")
    world.git(world.gateway, "commit", "-q", "-m", "a broken release branch")
    tip = world.git(world.gateway, "rev-parse", "local/epic-runner")
    failed = world.service.promote(run["id"])
    assert failed["state"] == "failed" and failed["error"]["phase"] == "promoting"
    assert world.launched == [] and world.git(world.gateway, "rev-parse", "local/epic-runner") == tip


def test_restart_marks_a_run_left_mid_work_as_interrupted_and_retryable(world):
    store = world.service.store
    run = store.create_run({"request": "@Hermes app: x", "target": "app", "title": "X", "bead_id": "hc-t9",
                            "state": "working", "_body": "x", "_owner": {"pid": 2 ** 22 + 999, "token": "dead"}})
    waiting = store.create_run({"request": "@Hermes", "state": "needs_input", "_body": ""})
    ready = store.create_run({"request": "@Hermes app: y", "state": "ready"})
    mine = store.create_run({"request": "@Hermes app: z", "state": "checking",
                             "_owner": {"pid": __import__("os").getpid(), "token": PROCESS_TOKEN}})

    assert world.build().recover() == [run["id"]]

    failed = world.service.get(run["id"])
    assert failed["state"] == "failed" and failed["error"]["phase"] == "interrupted"
    assert failed["actions"] == ["abandon", "retry"]
    assert world.service.get(waiting["id"])["state"] == "needs_input"
    assert world.service.get(ready["id"])["state"] == "ready"
    assert world.service.get(mine["id"])["state"] == "checking"  # this very process still owns it
    world.plan(FIX)
    assert world.service.retry(run["id"])["state"] == "ready"


def test_pipeline_cannot_reach_the_main_channel(world):
    """Nothing but ``promote`` / ``rollback`` writes a release branch or a stable channel."""
    main = world.git(world.app, "rev-parse", "main")
    world.plan(FIX)
    world.service.start("@Hermes app: one")
    world.plan({"write": {"bad.txt": "x"}, "summary": "- a"}, {"summary": "- b"})
    world.service.start("@Hermes app: two")
    world.plan({"blocked": "no"})
    world.service.start("@Hermes app: three")
    channels = world.service.list()["channels"]
    assert channels["app"]["stable"] == {"current": None, "previous": None}
    assert channels["gateway"]["stable"] == {"current": None, "previous": None}
    assert world.git(world.app, "rev-parse", "main") == main
    assert [t for t in world.git(world.app, "tag").splitlines() if not t.startswith("dev/")] == []
    assert not world.bd.of("close") and world.launched == []
    for build in (channels["app"]["dev"]["current"], channels["app"]["dev"]["previous"]):
        if build:
            assert world.git(world.app, "rev-parse", f"{build['tag']}^{{commit}}") == build["commit"]
