"""Dev builds carry every fix that waits on dev; each fix is still promoted alone."""

from tests.gateway.selfbuild.conftest import git

ONE = {"write": {"feature.txt": "one\n"}, "summary": "- First fix."}
TWO = {"write": {"other.txt": "two\n"}, "summary": "- Second fix."}
CLASH = {"write": {"feature.txt": "clash\n"}, "summary": "- Clashing fix."}


def _files(repo, commit):
    return set(git(repo, "ls-tree", "-r", "--name-only", commit).splitlines())


def _start(world, step, text):
    world.plan(step)
    run = world.service.start(text)
    assert run["state"] == "ready", run
    return run


def test_second_dev_build_carries_the_first_fix(world):
    first = _start(world, ONE, "@Hermes app: first thing is broken")
    second = _start(world, TWO, "@Hermes app: second thing is broken")

    build = second["build"]
    assert build["includes"] == [{"bead_id": first["bead_id"], "title": first["title"]}]
    assert build["left_out"] == []
    assert {"feature.txt", "other.txt"} <= _files(world.app, build["commit"])
    assert f"Also in this dev build: {first['bead_id']}" in build["notes"]
    assert first["build"]["includes"] == []
    # The run's branch holds its own fix only, so it is promoted alone.
    branch = git(world.app, "rev-parse", f"selfbuild/{second['bead_id']}")
    assert branch != build["commit"]
    assert "feature.txt" not in _files(world.app, branch)
    assert git(world.app, "rev-parse", f"{build['tag']}^{{commit}}") == build["commit"]
    # The worktree is back on the run's branch.
    tree = world.service.store.get_run(second["id"])["_worktree"]
    assert git(tree, "rev-parse", "--abbrev-ref", "HEAD") == f"selfbuild/{second['bead_id']}"


def test_promoting_one_fix_does_not_promote_the_fixes_its_build_carried(world):
    first = _start(world, ONE, "@Hermes app: first thing is broken")
    second = _start(world, TWO, "@Hermes app: second thing is broken")

    promoted = world.service.promote(second["id"])

    assert promoted["state"] == "promoted", promoted
    main = _files(world.app, "main")
    assert "other.txt" in main and "feature.txt" not in main
    assert world.service.get(first["id"])["state"] == "ready"


def test_a_fix_that_does_not_merge_is_left_out_and_named(world):
    first = _start(world, ONE, "@Hermes app: first thing is broken")
    second = _start(world, CLASH, "@Hermes app: the same thing is broken another way")

    build = second["build"]
    assert build["includes"] == []
    assert [ref["bead_id"] for ref in build["left_out"]] == [first["bead_id"]]
    assert f"Not in this dev build (does not merge with it): {first['bead_id']}" in build["notes"]
    assert build["commit"] == git(world.app, "rev-parse", f"selfbuild/{second['bead_id']}")
    assert git(world.app, "status", "--porcelain") == ""


def test_fixes_that_break_the_build_together_fall_back_to_the_fix_alone(world):
    first = _start(world, ONE, "@Hermes app: first thing is broken")
    # The fake build fails whenever break_build.txt is present next to feature.txt's fix.
    world.plan({"write": {"other.txt": "two\n"}, "summary": "- Second fix."})
    store = world.service.store
    store.update_run(first["id"], _commit=_commit_with(world, first, "break_build.txt"))

    second = world.service.start("@Hermes app: second thing is broken")

    assert second["state"] == "ready", second
    build = second["build"]
    assert build["includes"] == []
    assert [ref["bead_id"] for ref in build["left_out"]] == [first["bead_id"]]
    assert "break_build.txt" not in _files(world.app, build["commit"])


def _commit_with(world, run, name):
    """A commit on top of *run*'s fix that adds *name* (stands in for a fix that only breaks
    the build in company)."""
    tree = world.tmp / "extra"
    git(world.app, "worktree", "add", "-q", "--detach", str(tree), run["build"]["commit"])
    (tree / name).write_text("x\n")
    git(tree, "add", "-A")
    git(tree, "commit", "-q", "-m", "breaks in company")
    sha = git(tree, "rev-parse", "HEAD")
    git(world.app, "worktree", "remove", "--force", str(tree))
    return sha


def test_abandoning_a_carried_fix_rebuilds_dev_without_it(world):
    first = _start(world, ONE, "@Hermes app: first thing is broken")
    second = _start(world, TWO, "@Hermes app: second thing is broken")

    world.service.abandon(first["id"])

    again = world.service.get(second["id"])
    assert again["state"] == "ready"
    build = again["build"]
    assert build["id"] != second["build"]["id"] and build["includes"] == []
    assert "feature.txt" not in _files(world.app, build["commit"])
    assert build["tag"] != second["build"]["tag"]
    assert git(world.app, "rev-parse", f"{build['tag']}^{{commit}}") == build["commit"]
    assert world.service.list()["channels"]["app"]["dev"]["current"]["id"] == build["id"]


def test_abandoning_the_newest_fix_rebuilds_dev_from_the_one_still_waiting(world):
    first = _start(world, ONE, "@Hermes app: first thing is broken")
    second = _start(world, TWO, "@Hermes app: second thing is broken")

    world.service.abandon(second["id"])

    current = world.service.list()["channels"]["app"]["dev"]["current"]
    assert current["id"] == world.service.get(first["id"])["build"]["id"]
    assert current["id"] not in (first["build"]["id"], second["build"]["id"])
    files = _files(world.app, current["commit"])
    assert "feature.txt" in files and "other.txt" not in files


def test_abandoning_the_only_fix_rebuilds_nothing(world):
    first = _start(world, ONE, "@Hermes app: first thing is broken")

    world.service.abandon(first["id"])

    assert world.service.list()["channels"]["app"]["dev"]["current"]["id"] == first["build"]["id"]


def test_gateway_dev_builds_ride_the_train_too(world):
    first = _start(world, ONE, "@Hermes gateway: first thing is broken")
    second = _start(world, TWO, "@Hermes gateway: second thing is broken")

    build = second["build"]
    assert [ref["bead_id"] for ref in build["includes"]] == [first["bead_id"]]
    assert world.dev.deployed[-1] == build["commit"]
    assert {"feature.txt", "other.txt"} <= _files(world.gateway, build["commit"])
