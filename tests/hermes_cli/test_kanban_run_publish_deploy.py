"""Publish, deploy with an operation ID, staging probes and the receipt (hermes-agent-dkt.25, task 4.4).

Spec: beads-epic-runner design Decisions 9 and 14; requirements "Granted delivery goes to staging and
is observed" and "One receipt per delivery". The board side is the real run step, executor, handoff,
verification and integration (``test_kanban_run_delivery``'s world). The adapters are the real ones
(``gateway/epic_run_adapters.py``): the fork is a local bare repository, ``gh`` is a fake on disk,
and the staging target is a small git repository of shell scripts that keeps the practice target's
contract (deploy idempotent by operation ID, revision, health, smoke). The same flow against the
real practice target is ``test_kanban_run_practice_staging.py``.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from gateway import epic_run_adapters as adapters_mod
from gateway import epic_run_delivery as gwd
from gateway.epic_run_executor import ActionKindRegistry, ObserverRegistry
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_epic_run_chat as chat
from hermes_cli import kanban_epic_runs as runs
from hermes_cli import kanban_run_delivery as rd
from tests.hermes_cli import test_kanban_run_delivery as _delivery
from tests.hermes_cli.test_kanban_run_delivery import CHECKOUT, OBSERVED, DeliveryWorld
from tests.hermes_cli.test_kanban_run_integrate import BRANCH, FEATURE, REF
from tests.hermes_cli.test_kanban_run_worker import _git

pytestmark = pytest.mark.usefixtures("epic_beads_healthy")
conn, kanban_home, installed = _delivery.conn, _delivery.kanban_home, _delivery.installed  # shared fixtures

TARGET = "practice"
BASE = "main"  # the fork branch the PR targets; the run publishes its integration branch
SLUG = "owner/repo"
STAGING = {"id": "ep-1.1#c2", "text": "staging serves the revision",
           "probe": {"check": "the running revision", "expected": "the integrated SHA", "where": "staging",
                     "command": 'test "$(bin/revision)" = "$HERMES_STAGING_SHA"'}}


# --------------------------------------------------------------------------
# A fake gh, and a staging target with the practice target's contract
# --------------------------------------------------------------------------

FAKE_GH = r'''#!{python}
import json, os, sys
path = {state!r}
state = json.load(open(path)) if os.path.exists(path) else {{"prs": [], "calls": []}}
args = sys.argv[1:]
state["calls"].append(args)
def opt(name):
    return args[args.index(name) + 1] if name in args else None
code = 0
if args[:2] == ["pr", "list"]:
    rows = [{{"url": p["url"], "number": p["number"]}} for p in state["prs"]
            if p["repo"] == opt("--repo") and p["head"] == opt("--head") and p["base"] == opt("--base")
            and p["state"] == "open"]
    print(json.dumps(rows[:1]))
elif args[:2] == ["pr", "create"]:
    if state.get("fail_create"):
        sys.stderr.write("GraphQL: something went wrong\n")
        code = 1
    else:
        n = len(state["prs"]) + 1
        url = "https://github.com/%s/pull/%d" % (opt("--repo"), n)
        state["prs"].append({{"number": n, "url": url, "repo": opt("--repo"), "head": opt("--head"),
                              "base": opt("--base"), "title": opt("--title"), "state": "open"}})
        print(url)
else:
    code = 2
json.dump(state, open(path, "w"))
sys.exit(code)
'''

DEPLOY = r'''#!/bin/sh
# deploy <sha> --op <id>: idempotent by operation ID, like ~/Code/hermes-epic-staging.
here=$(cd "$(dirname "$0")/.." && pwd); st="$here/state"; mkdir -p "$st/ops"
sha=$1; op=$3
echo "$sha $op" >> "$st/deploy.log"
if [ -f "$st/ops/$op" ]; then
  if [ "$(cat "$st/ops/$op")" = "$sha" ]; then echo '{"replayed": true}'; exit 0; fi
  echo "operation $op is recorded for another revision" >&2; exit 2
fi
git -C "$here" cat-file -e "$sha^{commit}" 2>/dev/null || { echo "unknown revision $sha" >&2; exit 1; }
[ -f "$st/fail_deploy" ] && { echo "service did not start" >&2; exit 1; }
echo "$sha" > "$st/current"; echo "$sha" > "$st/ops/$op"
echo '{"replayed": false}'
'''
REVISION = '#!/bin/sh\nst="$(cd "$(dirname "$0")/.." && pwd)/state"\n' \
           '[ -f "$st/current" ] && cat "$st/current" && exit 0\necho down; exit 1\n'
HEALTH = '#!/bin/sh\nst="$(cd "$(dirname "$0")/.." && pwd)/state"\n[ -f "$st/current" ] && echo ok && exit 0\n' \
         'echo "unhealthy: down"; exit 1\n'
SMOKE = '#!/bin/sh\nst="$(cd "$(dirname "$0")/.." && pwd)/state"\n' \
        '[ -f "$st/fail_smoke" ] && { echo "smoke FAILED: forced"; exit 1; }\n' \
        '[ "$(cat "$st/current" 2>/dev/null)" = "$1" ] && echo "smoke ok" && exit 0\n' \
        'echo "smoke FAILED: running $(cat "$st/current" 2>/dev/null)"; exit 1\n'


def make_fake_gh(root: Path) -> tuple[Path, Path]:
    state = root / "gh-state.json"
    gh = root / "gh"
    gh.write_text(FAKE_GH.format(python=sys.executable, state=str(state)))
    gh.chmod(0o755)
    return gh, state


def gh_state(path: Path) -> dict:
    return json.loads(path.read_text()) if path.exists() else {"prs": [], "calls": []}


def make_target(root: Path) -> Path:
    """A staging target: its own git repository (it deploys its own revisions) with the scripts."""
    target = root / "staging"
    (target / "bin").mkdir(parents=True)
    _git(root, "init", "-q", "-b", "main", str(target))
    for name, text in (("deploy", DEPLOY), ("revision", REVISION), ("health", HEALTH), ("smoke", SMOKE)):
        (target / "bin" / name).write_text(text)
        (target / "bin" / name).chmod(0o755)
    (target / ".gitignore").write_text("state/\n")
    _git(target, "-c", "user.name=T", "-c", "user.email=t@example.invalid", "add", "-A")
    _git(target, "-c", "user.name=T", "-c", "user.email=t@example.invalid", "commit", "-q", "-m", "target")
    return target


def target_config(path: Path, **extra) -> dict:
    return {"run_staging_targets": {TARGET: {
        "path": str(path), "fetch": True, "deploy": "bin/deploy {sha} --op {operation_id}",
        "revision": "bin/revision", "health": "bin/health", "smoke": "bin/smoke {sha}", "timeout_seconds": 60,
        **extra}}}


def make_fork(world, root: Path) -> Path:
    """A bare repository as the run's fork, holding the base branch, and ``origin`` pointing at it."""
    fork = root / "fork.git"
    _git(root, "init", "-q", "--bare", str(fork))
    _git(world.repo, "remote", "add", "origin", str(fork))
    _git(world.repo, "push", "-q", "origin", f"{world.base}:refs/heads/{BASE}")
    return fork


class PublishWorld(DeliveryWorld):
    def set_terms(self, *, grant=False, criteria=(CHECKOUT,), target=TARGET, identity=None):
        terms = {"repo": {"path": str(self.repo), "fork_branch": BASE, "staging_target": target,
                          "identity": identity},
                 "integration_ref": REF, "deploy_grant": grant, "epic_title": "The epic",
                 "required": [{"issue_id": "ep-1.1", "criteria": list(criteria)}]}
        with kb.write_txn(self.conn):
            self.conn.execute("UPDATE epic_runs SET terms = ? WHERE id = ?", (json.dumps(terms), self.run_id))

    def messages(self, kind=None):
        return [m for m in self.conn.execute("SELECT * FROM epic_run_messages WHERE run_id = ? ORDER BY id",
                                             (self.run_id,)) if kind is None or m["kind"] == kind]


@pytest.fixture
def world(conn, kanban_home, tmp_path, monkeypatch):
    w = PublishWorld(conn, kanban_home, tmp_path, monkeypatch)
    try:
        yield w
    finally:
        w.close()


class Real:
    """The real adapters on a local fork, a fake gh and the scripted staging target."""

    def __init__(self, world, tmp_path, *, github=True, target_path=None, **target):
        self.root = tmp_path / "delivery"
        self.root.mkdir()
        self.fork = make_fork(world, self.root)
        self.gh, self.gh_state = make_fake_gh(self.root)
        self.target = Path(target_path) if target_path else make_target(self.root)
        cfg = target_config(self.target, **target)
        targets, errors = adapters_mod.load_staging_targets(cfg)
        assert errors == []
        self.publisher = adapters_mod.GitPublisher(
            gh=str(self.gh), github_repo=(lambda url: SLUG) if github else adapters_mod.github_repo)
        self.deployer = adapters_mod.CommandDeployer(targets)
        self.smoker = adapters_mod.CommandSmoker(targets)
        gwd.install(publisher=self.publisher, deployer=self.deployer, smoker=self.smoker)

    def fork_sha(self, branch):
        out = _git(self.fork, "for-each-ref", "--format=%(objectname)", f"refs/heads/{branch}").strip()
        return out or None

    def deploys(self):
        log = self.target / "state" / "deploy.log"
        return log.read_text().splitlines() if log.exists() else []

    def flag(self, name, on=True):
        (self.target / "state").mkdir(exist_ok=True)
        path = self.target / "state" / name
        path.write_text("1") if on else path.unlink(missing_ok=True)


def _restart(world, rounds=2):
    runs.run_step(world.conn, startup=True)
    world.drive(rounds)


# --------------------------------------------------------------------------
# Acceptance: with no grant, the run ends at an open PR and a question
# --------------------------------------------------------------------------

def test_without_a_grant_the_run_ends_at_an_open_pr_and_a_question(world, tmp_path):
    real = Real(world, tmp_path)
    world.set_terms(grant=False, identity=str(real.fork))
    world.hand_off(FEATURE, rounds=5)
    head = world.head()

    # The integration branch is on the fork as the PR branch; the fork branch itself never moved.
    assert real.fork_sha(BRANCH) == head and real.fork_sha(BASE) == world.base
    (pr,) = gh_state(real.gh_state)["prs"]
    assert (pr["repo"], pr["head"], pr["base"], pr["state"]) == (SLUG, BRANCH, BASE, "open")
    (publish,) = world.actions("publish")
    result = runs.action_result(publish)
    assert (result["published_sha"], result["pr_url"], result["pr_number"]) == (head, pr["url"], 1)

    # Nothing deployed; the run ended at the open PR, and its one receipt asks whether to deploy.
    assert world.actions("deploy") == [] and real.deploys() == []
    run = world.run()
    assert (run["status"], run["ended_at"] is not None) == (rd.DELIVERED, True)
    (receipt,) = world.messages("receipt")
    assert receipt["message_id"] == f"{world.run_id}:receipt"
    assert pr["url"] in receipt["body"] and head in receipt["body"]
    assert f"Should {head[:12]} go to staging?" in receipt["body"]
    assert "Routes:" not in receipt["body"]  # a run without routes names none

    _restart(world)  # a restart and more steps add no second receipt, PR or push
    assert len(world.messages("receipt")) == 1
    creates = [c for c in gh_state(real.gh_state)["calls"] if c[:2] == ["pr", "create"]]
    assert len(creates) == 1


def test_the_receipt_names_each_issues_route_model_and_versions(world, tmp_path):
    """7.1a (hermes-agent-dkt.35): the receipt records each issue's route with the adapter and
    vendor CLI versions qualified when its last attempt was claimed."""
    real = Real(world, tmp_path)
    world.set_terms(grant=False, identity=str(real.fork))
    claude = "claude-subscription-directsdk-experimental"
    with kb.write_txn(world.conn):
        def qualify(provider, model, adapter, version, cli, cli_version, at):
            return world.conn.execute(
                "INSERT INTO epic_run_route_qualifications (provider, model, lane, adapter, adapter_version, "
                "vendor_cli, vendor_cli_version, result, evidence, recorded_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (provider, model, "host-tools", adapter, version, cli, cli_version, "passed", "{}", at)).lastrowid
        def attempt(attempt_id, provider, model, adapter, at):
            world.conn.execute(
                "INSERT INTO epic_run_attempt_routes (attempt_run_id, run_id, issue_id, task_id, provider, model, "
                "lane, adapter, recorded_at) VALUES (?,?,?,?,?,?,?,?,?)",
                (attempt_id, world.run_id, "ep-1.1", "t_fake", provider, model, "host-tools", adapter, at))
        qualify("openai-codex", "gpt-6.2-sol", "codex_responses", "codex_responses src:aaa", None, None, 100)
        record = qualify(claude, "claude-sonnet-5-5", claude, f"{claude} plugin 0.3.4", "claude",
                         "2.1.319 (Claude Code)", 100)
        qualify(claude, "claude-sonnet-5-5", claude, f"{claude} plugin 0.3.5", "claude", "2.1.320", 300)
        attempt(900001, "openai-codex", "gpt-6.2-sol", "codex_responses", 150)  # an earlier attempt
        attempt(900002, claude, "claude-sonnet-5-5", claude, 200)  # the last attempt
    world.hand_off(FEATURE, rounds=5)
    assert world.run()["status"] == rd.DELIVERED
    (receipt,) = world.messages("receipt")
    lines = receipt["body"].splitlines()
    assert "Routes:" in lines
    (line,) = [x for x in lines if x.startswith("  ep-1.1:")]
    assert line == (f"  ep-1.1: {claude} / claude-sonnet-5-5 (host-tools lane, adapter {claude}; adapter version "
                    f"{claude} plugin 0.3.4, claude 2.1.319 (Claude Code), qualification record {record})")


def test_a_receipt_survives_a_restart_between_delivery_and_acknowledgement(world, tmp_path):
    real = Real(world, tmp_path)
    world.set_terms(grant=False, identity=str(real.fork))
    world.hand_off(FEATURE, rounds=5)
    home = "/profiles/default"
    with kb.write_txn(world.conn):
        world.conn.execute("UPDATE epic_runs SET origin = ? WHERE id = ?",
                           (json.dumps({"session_id": "s-1", "home": home}), world.run_id))
    (pending,) = [m for m in chat.undelivered_messages(world.conn, home) if m["kind"] == "receipt"]
    chat.note_attempt(world.conn, pending["message_id"])  # sent; the process dies before the ack
    _restart(world)
    (again,) = [m for m in chat.undelivered_messages(world.conn, home) if m["kind"] == "receipt"]
    assert again["message_id"] == pending["message_id"] and again["attempts"] == 1  # same ID: the chat dedups
    assert chat.mark_delivered(world.conn, again["message_id"])
    assert [m for m in chat.undelivered_messages(world.conn, home) if m["kind"] == "receipt"] == []
    assert len(world.messages("receipt")) == 1


# --------------------------------------------------------------------------
# Acceptance: a forced smoke failure leaves delivery open and names the running revision
# --------------------------------------------------------------------------

def test_a_forced_smoke_failure_leaves_delivery_open_and_names_the_running_revision(world, tmp_path):
    real = Real(world, tmp_path)
    world.set_terms(grant=True, criteria=(CHECKOUT, STAGING, OBSERVED), identity=str(real.fork))
    real.flag("fail_smoke")
    world.hand_off(FEATURE, rounds=7)
    head = world.head()

    (deploy,) = world.actions("deploy")
    assert (deploy["status"], runs.action_result(deploy)["deployed_revision"]) == ("accepted", head)
    (smoke,) = world.actions("smoke")
    result = runs.action_result(smoke)
    verdict = {p["criterion_id"]: p["passed"] for p in result["probes"]}
    assert result["revision"] == head
    assert verdict == {"staging:health": True, "staging:smoke": False, "ep-1.1#c2": True}

    run = world.run()
    assert (run["status"], run["ended_at"]) == ("active", None)
    (message,) = [m for m in world.messages("blocker") if m["message_id"].endswith(f"smoke_failed:{smoke['id']}")]
    assert "Delivery stays open" in message["body"] and f"staging is running {head}" in message["body"]
    assert "staging:smoke" in message["body"]
    assert world.question("observation:") == [] and world.messages("receipt") == []


# --------------------------------------------------------------------------
# Granted delivery: deploy with the operation ID, probes, one receipt
# --------------------------------------------------------------------------

def test_granted_delivery_deploys_under_the_operation_id_and_sends_one_receipt(world, tmp_path):
    real = Real(world, tmp_path)
    world.set_terms(grant=True, criteria=(CHECKOUT, STAGING, OBSERVED), identity=str(real.fork))
    assert _git(real.target, "cat-file", "-t", "HEAD").strip() == "commit"
    world.hand_off(FEATURE, rounds=7)
    head = world.head()

    (deploy,) = world.actions("deploy")
    op = runs.operation_id(world.run_id, deploy["action_key"])
    token = adapters_mod.command_operation_id(op)
    assert real.deploys() == [f"{head} {token}"]  # fetched from the run's repository, then deployed
    assert (real.target / "state" / "ops" / token).read_text().strip() == head
    assert runs.action_result(deploy)["target_operation_id"] == token

    (question,) = world.question("observation:")
    chat.answer_question(world.conn, world.run_id, "yes", question_id=question["id"])
    world.drive(1)
    assert world.run()["status"] == rd.DELIVERED
    (receipt,) = world.messages("receipt")
    body = receipt["body"]
    pr_url = gh_state(real.gh_state)["prs"][0]["url"]
    for expected in (pr_url, f"Staging {TARGET} runs {head}", op, token, "staging:health: passed",
                     "staging:smoke: passed", "ep-1.1#c2: passed", 'question #', '"yes"', "Follow-ups: none.",
                     "Peak overlap", "elapsed"):
        assert expected in body, (expected, body)
    _restart(world)
    assert len(world.messages("receipt")) == 1 and len(real.deploys()) == 1


def test_an_unknown_deploy_is_settled_by_the_revision_without_deploying_again(world, tmp_path, monkeypatch):
    monkeypatch.setattr(runs, "OBSERVE_RETRY_SECONDS", 0)
    real = Real(world, tmp_path)

    class LostAck(adapters_mod.CommandDeployer):
        def deploy(self, request):
            super().deploy(request)
            raise ConnectionError("the acknowledgement was lost")

    gwd.install(deployer=LostAck(real.deployer.targets))
    world.set_terms(grant=True, criteria=(CHECKOUT, STAGING), identity=str(real.fork))
    world.hand_off(FEATURE, rounds=9)

    (deploy,) = world.actions("deploy")
    assert (deploy["status"], deploy["outcome"]) == ("accepted", "succeeded")
    assert runs.action_result(deploy)["observation"]["deployed_revision"] == world.head()
    assert len(real.deploys()) == 1  # settled by reading the revision: never deployed again
    assert world.run()["status"] == rd.DELIVERED


def test_one_run_holds_the_staging_target(world, tmp_path):
    real = Real(world, tmp_path)
    world.set_terms(grant=True, criteria=(CHECKOUT, OBSERVED), identity=str(real.fork))
    world.hand_off(FEATURE, rounds=7)
    assert len(real.deploys()) == 1 and world.question("observation:")
    other = _delivery._ready_run(world, "ep-2")  # a second run, ready to deliver to the same target
    terms = json.loads(runs.get_run(world.conn, other)["terms"])
    terms["repo"].update(fork_branch=BASE, identity=str(real.fork), staging_target=TARGET)
    with kb.write_txn(world.conn):
        world.conn.execute("UPDATE epic_runs SET terms = ? WHERE id = ?", (json.dumps(terms), other))
    world.drive(2)
    assert real.fork_sha(f"{BRANCH}-2") == world.base  # it published, then waits for the target
    held = [json.loads(e["payload"]) for e in runs.list_events(world.conn, other) if e["kind"] == "staging_target_held"]
    assert held == [{"target": TARGET, "holder": world.run_id}] and len(real.deploys()) == 1


# --------------------------------------------------------------------------
# The publisher
# --------------------------------------------------------------------------

def _publish_request(world, real_fork, **over):
    fields = dict(run_id=world.run_id, operation_id=f"{world.run_id}/publish:x:1", sha=world.base, ref=REF,
                  fork_branch=BASE, repo=str(world.repo), fork_identity=str(real_fork), epic_id="ep-1",
                  title="ep-1: The epic", issues=("ep-1.1",))
    fields.update(over)
    return gwd.PublishRequest(**fields)


def _pr_creates(state):
    return [c for c in gh_state(state)["calls"] if c[:2] == ["pr", "create"]]


def test_the_publisher_is_idempotent_and_reuses_the_open_pr(world, tmp_path):
    real = Real(world, tmp_path)
    request = _publish_request(world, real.fork)
    first = real.publisher.publish(request)
    again = real.publisher.publish(request)
    assert first == again and first.published_ref == f"refs/heads/{BRANCH}"
    assert real.fork_sha(BRANCH) == world.base and len(_pr_creates(real.gh_state)) == 1
    assert real.publisher.observe(request) == first
    # A PR created but not acknowledged is found on the next round instead of opened twice.
    state = gh_state(real.gh_state)
    state["fail_create"] = True
    real.gh_state.write_text(json.dumps(state))
    assert real.publisher.publish(request).pr_url == first.pr_url


def test_the_publisher_refuses_any_remote_but_the_fork(world, tmp_path):
    real = Real(world, tmp_path)
    upstream = tmp_path / "upstream.git"
    _git(tmp_path, "init", "-q", "--bare", str(upstream))
    _git(world.repo, "remote", "add", "upstream", str(upstream))
    # The run's identity is the upstream's URL? Only if a remote both fetches from and pushes to it.
    _git(world.repo, "remote", "set-url", "--push", "upstream", str(real.fork))
    with pytest.raises(gwd.DeliveryFailed, match="refusing to push"):
        real.publisher.publish(_publish_request(world, real.fork, fork_identity=str(upstream)))
    with pytest.raises(gwd.DeliveryFailed, match="no fork identity"):
        real.publisher.publish(_publish_request(world, real.fork, fork_identity=None))
    with pytest.raises(gwd.DeliveryFailed, match="fork branch"):
        real.publisher.publish(_publish_request(world, real.fork, publish_branch=BASE))
    assert _git(upstream, "for-each-ref").strip() == "" and real.fork_sha(BRANCH) is None
    assert real.fork_sha(BASE) == world.base


def test_the_publisher_pushes_fast_forward_only_and_names_a_branch_from_terms(world, tmp_path):
    real = Real(world, tmp_path)
    named = real.publisher.publish(_publish_request(world, real.fork, publish_branch="hermes/ep-1"))
    assert named.published_ref == "refs/heads/hermes/ep-1" and real.fork_sha("hermes/ep-1") == world.base
    _git(world.repo, "commit", "-q", "--allow-empty", "-m", "elsewhere")
    diverged = _git(world.repo, "rev-parse", "HEAD").strip()
    _git(world.repo, "push", "-q", "origin", f"{diverged}:refs/heads/{BRANCH}")
    with pytest.raises(gwd.DeliveryFailed, match="refused the push"):
        real.publisher.publish(_publish_request(world, real.fork, sha=world.base))
    assert real.fork_sha(BRANCH) == diverged


def test_a_fork_without_pull_requests_publishes_the_branch_and_says_so(world, tmp_path):
    real = Real(world, tmp_path, github=False)
    world.set_terms(grant=False, identity=str(real.fork))
    world.hand_off(FEATURE, rounds=5)
    head = world.head()
    assert real.fork_sha(BRANCH) == head and gh_state(real.gh_state)["calls"] == []
    assert world.run()["status"] == rd.DELIVERED
    (receipt,) = world.messages("receipt")
    assert f"Published refs/heads/{BRANCH} with no PR" in receipt["body"] and "not on GitHub" in receipt["body"]


def test_publish_observation_reads_the_fork_and_never_pushes(world, tmp_path):
    real = Real(world, tmp_path)
    request = _publish_request(world, real.fork)
    with pytest.raises(gwd.DeliveryFailed, match="not at"):
        real.publisher.observe(request)
    _git(world.repo, "push", "-q", "origin", f"{world.base}:refs/heads/{BRANCH}")
    with pytest.raises(gwd.DeliveryFailed, match="no PR"):
        real.publisher.observe(request)
    assert gh_state(real.gh_state)["prs"] == []


def test_github_remotes_are_recognised():
    for url in ("https://github.com/owner/repo.git", "git@github.com:owner/repo.git", "ssh://git@github.com/owner/repo"):
        assert adapters_mod.github_repo(url) == SLUG
    assert adapters_mod.github_repo("/tmp/fork.git") is None


# --------------------------------------------------------------------------
# The deployer and smoker
# --------------------------------------------------------------------------

def _deploy_request(world, sha, op="er_1/deploy:x:1", target=TARGET):
    return gwd.DeployRequest(run_id="er_1", operation_id=op, sha=sha, staging_target=target, repo=str(world.repo))


def test_the_deployer_never_redeploys_a_repeated_operation_id(world, tmp_path):
    real = Real(world, tmp_path)
    first = real.deployer.deploy(_deploy_request(world, world.base))
    assert (first.deployed_revision, first.repeated) == (world.base, False)
    again = real.deployer.deploy(_deploy_request(world, world.base))
    assert again.repeated is True and len(real.deploys()) == 2  # the target replayed it, nothing new ran
    _git(world.repo, "commit", "-q", "--allow-empty", "-m", "next")
    other = _git(world.repo, "rev-parse", "HEAD").strip()
    with pytest.raises(gwd.DeliveryFailed, match="exited 2"):  # the ID reused for another SHA
        real.deployer.deploy(_deploy_request(world, other))
    assert real.smoker.smoke(gwd.SmokeRequest("er_1", "op", world.base, TARGET, ())).revision == world.base


def test_the_deployer_reports_what_it_cannot_do(world, tmp_path):
    real = Real(world, tmp_path)
    with pytest.raises(gwd.DeliveryFailed, match="not configured"):
        real.deployer.deploy(_deploy_request(world, world.base, target="nowhere"))
    real.flag("fail_deploy")
    with pytest.raises(gwd.DeliveryFailed, match="staging is running nothing"):
        real.deployer.deploy(_deploy_request(world, world.base))
    real.flag("fail_deploy", on=False)
    assert real.deployer.observe(_deploy_request(world, world.base, op="er_1/deploy:y:1")) is None  # cannot tell
    # A target idempotent by operation ID settles it by issuing the same operation again.
    replaying = adapters_mod.CommandDeployer(adapters_mod.load_staging_targets(
        target_config(real.target, replay_on_observe=True))[0])
    settled = replaying.observe(_deploy_request(world, world.base, op="er_1/deploy:y:1"))
    assert settled.deployed_revision == world.base
    assert replaying.observe(_deploy_request(world, world.base, op="er_1/deploy:y:1")) == settled
    assert len(real.deploys()) == 2  # the failed attempt and the one settled operation


def test_a_staging_probe_without_a_command_fails(world, tmp_path):
    real = Real(world, tmp_path)
    real.deployer.deploy(_deploy_request(world, world.base))
    probes = (gwd.StagingProbe("c1", "ep-1.1", "look", "ok"), gwd.StagingProbe("c2", "ep-1.1", "t", "0", "exit 0"))
    result = real.smoker.smoke(gwd.SmokeRequest("er_1", "op", world.base, TARGET, probes))
    assert [(p.criterion_id, p.passed) for p in result.probes] == [
        ("staging:health", True), ("staging:smoke", True), ("c1", False), ("c2", True)]


def test_operation_ids_become_safe_distinct_command_tokens():
    op = "er_0a1b2c3d/deploy:" + "f" * 40 + ":1"
    token = adapters_mod.command_operation_id(op)
    assert "/" not in token and len(token) <= 128 and token[0].isalnum()
    assert token != adapters_mod.command_operation_id(op.replace("/", "."))
    assert adapters_mod.command_operation_id("run-006") == "run-006"


# --------------------------------------------------------------------------
# Config and wiring
# --------------------------------------------------------------------------

def test_staging_targets_come_from_config(tmp_path):
    cfg = target_config(tmp_path)
    cfg["run_staging_targets"]["broken"] = {"path": str(tmp_path)}
    cfg["run_staging_targets"]["bad_flag"] = {"path": "x", "deploy": "d", "revision": "r", "fetch": "yes"}
    targets, errors = adapters_mod.load_staging_targets(cfg)
    assert list(targets) == [TARGET] and len(errors) == 2
    assert adapters_mod.find_target(targets, str(tmp_path)) is targets[TARGET]  # by path, too
    assert adapters_mod.load_staging_targets({}) == ({}, [])


def test_install_from_config_registers_the_real_adapters(tmp_path):
    registry, observers = ActionKindRegistry(), ObserverRegistry()
    adapters_mod.install_from_config(target_config(tmp_path), registry=registry, observers=observers)
    assert {"publish", "deploy", "smoke"} <= registry.kinds()
    assert {"publish", "deploy"} <= observers.kinds()
    assert rd.PHASE_NAME in runs._PHASES and "receipt" in rd._DELIVERED_HOOKS


def test_the_gateway_installs_the_adapters_from_config():
    watchers = Path(adapters_mod.__file__).with_name("kanban_watchers.py").read_text()
    assert "install_epic_runs(kanban_cfg)" in watchers  # gateway.epic_run_install.install_all (dkt.51)
    source = Path(adapters_mod.__file__).with_name("epic_run_install.py").read_text()
    assert "epic_run_adapters.install_from_config(kanban_cfg)" in source
    assert "epic_run_delivery.install()" not in source
