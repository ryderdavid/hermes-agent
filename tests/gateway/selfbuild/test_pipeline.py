"""A run from request to dev build, with a fake worker, fake build tools and real git."""

import threading

import pytest

from gateway.selfbuild.service import SelfBuildError, ack_text
from gateway.selfbuild.store import STATES
from tests.gateway.selfbuild.conftest import DEV_PACKAGE
from tests.waiting import wait_until

FIX = {"write": {"feature.txt": "fixed\n"}, "summary": "# Summary\n- The picker keeps its rows.\n- Tests added."}


def test_app_request_becomes_a_tagged_dev_build(world):
    world.plan(FIX)
    main_before = world.git(world.app, "rev-parse", "main")
    events = []
    world.service.add_listener(events.append)

    run = world.service.start("@Hermes app: the model picker flickers when the list reloads")

    assert run["state"] == "ready" and run["target"] == "app" and run["kind"] == "bug"
    assert run["title"] == "The model picker flickers when the list reloads"
    assert run["bead_id"] == "hc-t1" and run["attempt"] == 1 and run["error"] is None
    assert run["actions"] == ["abandon", "promote"]
    build = run["build"]
    assert build["id"] == "app-dev-0001" and build["channel"] == "dev" and build["target"] == "app"
    assert build["version"] == "3.0.0-compose.12-dev.1" and build["tag"] == "dev/hc-t1-1"
    assert build["apk"]["package"] == DEV_PACKAGE and build["apk"]["size"] > 0 and build["gateway"] is None
    assert build["notes"] == "- The picker keeps its rows.\n- Tests added."
    # The tag is annotated and names the commit on the run's branch; main did not move.
    assert world.git(world.app, "rev-parse", "dev/hc-t1-1^{commit}") == build["commit"]
    assert world.git(world.app, "cat-file", "-t", "dev/hc-t1-1") == "tag"
    assert world.git(world.app, "rev-parse", "selfbuild/hc-t1") == build["commit"]
    assert world.git(world.app, "rev-parse", "main") == main_before
    subject = world.git(world.app, "log", "-1", "--format=%s", build["commit"])
    assert subject == "fix: The model picker flickers when the list reloads (hc-t1)"
    assert ".selfbuild" not in world.git(world.app, "ls-tree", "-r", "--name-only", build["commit"])
    channels = world.service.list()["channels"]
    assert channels["app"]["dev"] == {"current": build, "previous": None}
    assert channels["app"]["stable"] == {"current": None, "previous": None}
    assert world.service.apk_path("app-dev-0001").read_bytes()
    # Every state the run passed through was announced, in order, with the channels.
    states = [e["run"]["state"] for e in events]
    assert [s for i, s in enumerate(states) if i == 0 or states[i - 1] != s] == [
        "filing", "working", "checking", "building", "ready"]
    assert all(e["channels"]["app"]["dev"]["current"] in (None, build) for e in events)
    assert set(states) <= set(STATES)
    # The bead: filed in the app repository's main checkout, claimed, noted, never closed.
    create = world.bd.of("create")[0]
    assert world.bd.calls[0][1] == world.app and create[1] == run["title"]
    assert create[create.index("--type") + 1] == "bug" and "self-build" in create[create.index("--labels") + 1]
    assert world.bd.of("update")[0] == ["update", "hc-t1", "--claim"]
    assert not world.bd.of("close")
    assert "Filed hc-t1 (app)" in ack_text(run)


def test_bead_description_carries_the_request_and_its_origin(world):
    world.plan(FIX)
    run = world.service.start("@Hermes gateway: cron jobs run twice")
    create = world.bd.of("create")[0]
    body = open(create[create.index("--body-file") + 1]).read()
    assert "@Hermes gateway: cron jobs run twice" in body
    assert f"Filed by self-build run {run['id']} without a chat." in body
    assert "# Self-build context" in body


def test_failed_check_fails_the_run_and_changes_no_channel(world):
    world.plan(FIX)
    world.service.start("@Hermes app: first fix")
    before = world.service.store.channels_bytes()
    tags_before = world.git(world.app, "tag")
    world.plan({"write": {"bad.txt": "x"}, "summary": "- a"}, {"summary": "- still bad"})

    run = world.service.start("@Hermes app: second fix breaks a check")

    assert run["state"] == "failed" and run["build"] is None
    assert run["error"]["phase"] == "checking" and "check failed" in run["error"]["summary"].lower()
    assert run["actions"] == ["abandon", "retry"]
    assert world.service.store.channels_bytes() == before
    assert world.git(world.app, "tag") == tags_before
    assert any("failed in checking" in args[3] for args in world.bd.of("update") if "--append-notes" in args)


def test_one_repair_round_can_save_the_run(world):
    world.plan({"write": {"bad.txt": "x", "feature.txt": "v1"}, "summary": "- first try"},
               {"delete": ["bad.txt"], "summary": "- Fixed after the check failed."})
    run = world.service.start("@Hermes app: needs a repair round")
    assert run["state"] == "ready" and run["build"]["notes"] == "- Fixed after the check failed."
    prompts = sorted(p.name for p in world.service.store.run_dir(run["id"]).glob("prompt-*.md"))
    assert prompts == ["prompt-1-0.md", "prompt-1-1.md"]
    assert "they FAILED" in (world.service.store.run_dir(run["id"]) / "prompt-1-1.md").read_text()


def test_no_change_and_blocked_are_failures(world):
    world.plan({"summary": "- nothing to do"})
    run = world.service.start("@Hermes app: nothing changes")
    assert run["state"] == "failed" and run["error"]["summary"] == "The agent made no change"
    world.plan({"blocked": "This needs a design decision.\nSecond line."})
    run = world.service.start("@Hermes app: cannot be done")
    assert run["state"] == "failed" and run["error"]["phase"] == "working"
    assert "This needs a design decision" in run["error"]["summary"]
    assert world.service.list()["channels"]["app"]["dev"]["current"] is None


def test_broken_build_and_wrong_package_publish_nothing(world):
    world.plan({"write": {"break_build.txt": "x"}, "summary": "- a"})
    run = world.service.start("@Hermes app: the build breaks")
    assert run["state"] == "failed" and run["error"]["phase"] == "building"
    assert "compile error" in run["error"]["log_tail"]
    raw = {**world.raw, "repos": {**world.raw["repos"], "app": {
        **world.raw["repos"]["app"], "dev_package": "com.example.other"}}}
    world.plan(FIX)
    run = world.build(settings=raw).start("@Hermes app: wrong package")
    assert run["state"] == "failed" and "package" in run["error"]["summary"]
    assert world.service.store.channels_bytes() == b"" and world.git(world.app, "tag") == ""


def test_unclear_request_asks_then_continues_on_the_answer(world):
    world.plan(FIX)
    run = world.service.start("@Hermes fix this issue I found")
    assert run["state"] == "needs_input" and run["target"] is None and run["bead_id"] is None
    assert [o["id"] for o in run["question"]["options"]] == ["app", "gateway"]
    assert run["actions"] == ["answer", "abandon"] and not world.bd.calls
    assert "app or the gateway" in ack_text(run)
    with pytest.raises(SelfBuildError):
        world.service.answer(run["id"], text="hmm")
    run = world.service.answer(run["id"], option_id="app")
    assert run["state"] == "ready" and run["question"] is None and run["bead_id"] == "hc-t1"


def test_bare_tag_asks_what_to_do(world):
    world.plan(FIX)
    run = world.service.start("@Hermes")
    assert run["state"] == "needs_input" and run["question"]["text"] == "What should I fix or build?"
    run = world.service.answer(run["id"], text="app: the drawer button is cut off")
    assert run["state"] == "ready" and run["target"] == "app"
    assert run["request"] == "@Hermes app: the drawer button is cut off"


def test_bead_that_cannot_be_filed_fails_in_filing_and_retry_files_it(world):
    world.bd.fail_create = True
    run = world.service.start("@Hermes app: the button is cut off")
    assert run["state"] == "failed" and run["error"]["phase"] == "filing" and run["bead_id"] is None
    assert "database is locked" in run["error"]["log_tail"] and "could not file" in ack_text(run)
    world.bd.fail_create = False
    world.plan(FIX)
    run = world.service.retry(run["id"])
    assert run["state"] == "ready" and run["attempt"] == 2 and run["build"]["tag"] == "dev/hc-t1-2"


def test_retry_makes_a_new_attempt_on_the_same_bead(world):
    world.plan({"write": {"bad.txt": "x"}, "summary": "- a"}, {"summary": "- b"})
    failed = world.service.start("@Hermes app: flaky fix")
    assert failed["state"] == "failed"
    with pytest.raises(SelfBuildError):
        world.service.promote(failed["id"])
    world.plan({"delete": ["bad.txt"], "write": {"feature.txt": "ok"}, "summary": "- Works now."})
    run = world.service.retry(failed["id"])
    assert (run["id"], run["bead_id"], run["attempt"], run["state"]) == (failed["id"], "hc-t1", 2, "ready")
    assert run["build"]["tag"] == "dev/hc-t1-2" and len(world.bd.of("create")) == 1
    with pytest.raises(SelfBuildError):
        world.service.retry(run["id"])


def test_dev_rollback_swaps_current_and_previous(world):
    world.plan(FIX)
    first = world.service.start("@Hermes app: first")
    world.plan({"write": {"feature.txt": "second\n"}, "summary": "- second"})
    second = world.service.start("@Hermes app: second")
    assert world.service.get(first["id"])["actions"] == ["abandon", "promote"]
    assert "rollback" in world.service.get(second["id"])["actions"]

    result = world.service.rollback("app", "dev")

    dev = result["channels"]["app"]["dev"]
    assert dev["current"]["id"] == first["build"]["id"] and dev["previous"]["id"] == second["build"]["id"]
    assert result["run"]["id"] == second["id"] and result["run"]["state"] == "rolled_back"
    assert result["run"]["actions"] == []
    assert world.service.get(first["id"])["state"] == "ready"
    # Same versionCode on every dev build: the older APK installs over the newer one.
    assert world.service.apk_path(first["build"]["id"]).is_file()
    with pytest.raises(SelfBuildError):
        world.service.rollback("app", "stable")
    with pytest.raises(SelfBuildError):
        world.service.rollback("phone", "dev")


def test_abandon_stops_the_worker_and_keeps_the_branch(world):
    started, release = world.tmp / "started", world.tmp / "release"
    world.plan({"write": {"feature.txt": "half"}, "started": str(started), "wait_for": str(release),
                "summary": "- never"})
    service = world.build(spawn=lambda fn, *args: threading.Thread(target=fn, args=args, daemon=True).start())
    run = service.start("@Hermes app: a long job")
    assert run["state"] in ("working", "checking")
    wait_until(started.exists, what="the worker started")

    abandoned = service.abandon(run["id"])

    assert abandoned["state"] == "abandoned" and abandoned["actions"] == ["retry"]
    wait_until(lambda: run["id"] not in service._active, what="the worker thread ended")
    assert service.get(run["id"])["state"] == "abandoned" and service.get(run["id"])["build"] is None
    assert world.git(world.app, "rev-parse", "--verify", "selfbuild/hc-t1")
    # Uncommitted work is not thrown away: the worktree stays for a retry.
    assert (world.app / ".worktrees" / "sb-hc-t1" / "feature.txt").read_text() == "half"
    assert service.list()["channels"]["app"]["dev"]["current"] is None
    assert service.list(include_closed=False)["runs"] == []
    assert [r["id"] for r in service.list()["runs"]] == [run["id"]]


def test_runs_for_one_repository_queue(world):
    first_started, release = world.tmp / "first", world.tmp / "release"
    world.plan({"write": {"feature.txt": "one"}, "started": str(first_started), "wait_for": str(release),
                "summary": "- one"}, {"write": {"other.txt": "two"}, "summary": "- two"})
    service = world.build(spawn=lambda fn, *args: threading.Thread(target=fn, args=args, daemon=True).start())
    first = service.start("@Hermes app: first in line")
    wait_until(first_started.exists, what="the first worker started")
    second = service.start("@Hermes app: second in line")
    wait_until(lambda: service.get(second["id"])["phase_text"] == "Waiting for another run on this repository",
               what="the second run queued")
    assert service.get(second["id"])["build"] is None
    release.write_text("go")
    wait_until(lambda: service.get(second["id"])["state"] == "ready", what="the second run finished")
    assert service.get(first["id"])["state"] == "ready"
    assert service.get(first["id"])["build"]["id"] == "app-dev-0001"
    assert service.get(second["id"])["build"]["id"] == "app-dev-0002"


def test_gateway_request_deploys_to_the_dev_gateway(world):
    world.plan(FIX)
    tip = world.git(world.gateway, "rev-parse", "local/epic-runner")
    run = world.service.start("@Hermes gateway: cron jobs run twice after a restart")
    build = run["build"]
    assert run["state"] == "ready" and run["bead_id"] == "hermes-agent-t1"
    assert world.dev.deployed == [build["commit"]]
    assert build["apk"] is None and build["gateway"] == {"url": "http://127.0.0.1:9121", "api_port": 8652,
                                                        "healthy": True}
    assert build["tag"] == "dev/hermes-agent-t1-1"
    assert world.git(world.gateway, "rev-parse", f"{build['tag']}^{{commit}}") == build["commit"]
    assert world.git(world.gateway, "rev-parse", "local/epic-runner") == tip
    assert world.service.list()["channels"]["gateway"]["dev"]["current"] == build


def test_unhealthy_dev_gateway_fails_the_run_with_nothing_published(world):
    world.plan(FIX)
    world.dev.fail = "The dev gateway did not become healthy on this commit; the previous one is running again"
    run = world.service.start("@Hermes gateway: cron jobs run twice after a restart")
    assert run["state"] == "failed" and run["error"]["phase"] == "building"
    assert "did not become healthy" in run["error"]["summary"] and run["build"] is None
    assert world.service.store.channels_bytes() == b"" and world.git(world.gateway, "tag") == ""


def test_same_message_key_files_one_run(world):
    world.plan(FIX)
    first = world.service.start("@Hermes app: once", message_key="adm-1")
    again = world.service.start("@Hermes app: once", message_key="adm-1")
    assert again["id"] == first["id"] and len(world.service.list()["runs"]) == 1


def test_disabled_feature_starts_nothing(world):
    service = world.build(settings={**world.raw, "enabled": False})
    assert service.enabled() is False
    with pytest.raises(SelfBuildError):
        service.start("@Hermes app: anything")
    assert service.list()["runs"] == []


def test_the_app_build_env_names_the_sdk_and_expands_the_home_folder():
    """A fresh worktree has no local.properties: the SDK location must come from the env."""
    import os

    from gateway.selfbuild.pipeline import Job
    from gateway.selfbuild.settings import DEFAULTS, parse_settings

    assert "ANDROID_HOME" in DEFAULTS["repos"]["app"]["env"]
    job = Job.__new__(Job)
    job.settings = parse_settings({"repos": {"app": {"env": {"ANDROID_HOME": "~/sdk"}}}})
    job.home = None
    assert job.env("app")["ANDROID_HOME"] == os.path.expanduser("~/sdk")
