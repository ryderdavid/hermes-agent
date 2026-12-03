"""Delivery: publication authorised by checkout evidence, delivery confirmed on staging
(hermes-agent-dkt.23, task 4.2a).

Spec: beads-epic-runner design Decision 9; requirements "Delivery is measured against the confirmed
required set", "Granted delivery goes to staging and is observed" and "A staging probe without a
grant". These tests drive the real run step, executor, handoff, verification, integration and final
combined check on a disposable repository. Only the publish, deploy and smoke adapters (bead 4.4) are
fakes, plugged in through the handler contract in ``gateway/epic_run_delivery.py``.
"""

from __future__ import annotations

import json

import pytest

from gateway import epic_run_delivery as gwd
from gateway.epic_run_executor import DEFAULT_OBSERVERS, DEFAULT_REGISTRY, ExecutorAction, ObservedAction
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_epic_run_chat as chat
from hermes_cli import kanban_epic_runs as runs
from hermes_cli import kanban_epic_snapshot as snap
from hermes_cli import kanban_run_admission as adm
from hermes_cli import kanban_run_checkouts as rco
from hermes_cli import kanban_run_delivery as rd
from hermes_cli import kanban_run_handoff as handoff
from hermes_cli import kanban_run_integrate as ri
from hermes_cli import kanban_run_release as release
from hermes_cli import kanban_run_verify as rv
from hermes_cli.kanban_run_cards import create_run_card
from tests.hermes_cli.test_kanban_run_integrate import BRANCH, FEATURE, REF, IntegrateWorld
from tests.hermes_cli.test_kanban_run_verify import CHECK, LocalContext
from tests.hermes_cli import test_kanban_run_verify as _verify_tests
from tests.hermes_cli.test_kanban_run_worker import _git, _restore_writable

pytestmark = pytest.mark.usefixtures("epic_beads_healthy")
conn, kanban_home = _verify_tests.conn, _verify_tests.kanban_home  # shared fixtures

TARGET = "practice-staging"
CHECKOUT = {"id": "ep-1.1#c1", "text": "feature file exists",
            "probe": {"check": "feature.txt exists", "expected": "exit 0", "where": "checkout",
                      "command": "test -f feature.txt"}}
STAGING = {"id": "ep-1.1#c2", "text": "staging serves the feature",
           "probe": {"check": "GET /feature", "expected": "200", "where": "staging", "command": "curl staging/feature"}}
OBSERVED = {"id": "ep-1.1#c3", "text": "the owner sees the feature",
            "probe": {"check": "open the feature page", "expected": "it renders", "where": "observation",
                      "observer": "owner"}}


# --------------------------------------------------------------------------
# Fake adapters (bead 4.4 supplies the real ones)
# --------------------------------------------------------------------------

class FakePublisher:
    def __init__(self):
        self.calls = []

    def publish(self, req):
        self.calls.append(req)
        return gwd.PublishResult(f"refs/heads/{req.fork_branch}", req.sha, "https://example.invalid/pr/7", 7)

    def observe(self, req):
        return None


class FakeDeployer:
    def __init__(self):
        self.calls, self.observed = [], []
        self.lose_ack = False
        self.visible = True

    def deploy(self, req):
        self.calls.append(req)
        if self.lose_ack:
            raise RuntimeError("connection reset after the deploy was accepted")
        return gwd.DeployResult(req.sha, req.operation_id, req.staging_target)

    def observe(self, req):
        self.observed.append(req)
        if not self.visible:
            return None  # staging still shows the old revision
        return gwd.DeployResult(req.sha, req.operation_id, req.staging_target)


class FakeSmoker:
    def __init__(self):
        self.calls = []
        self.revision = None  # None: the revision asked for
        self.passing = True

    def smoke(self, req):
        self.calls.append(req)
        return gwd.SmokeResult(self.revision or req.sha,
                               tuple(gwd.ProbeResult(p.criterion_id, self.passing) for p in req.probes))


class Adapters:
    def __init__(self):
        self.publisher, self.deployer, self.smoker = FakePublisher(), FakeDeployer(), FakeSmoker()

    def register(self):
        gwd.install(publisher=self.publisher, deployer=self.deployer, smoker=self.smoker)


# --------------------------------------------------------------------------
# The world
# --------------------------------------------------------------------------

class DeliveryWorld(IntegrateWorld):
    def set_terms(self, *, grant=False, criteria=(CHECKOUT,), target=TARGET):
        terms = {"repo": {"path": str(self.repo), "fork_branch": BRANCH, "staging_target": target,
                          "identity": "https://example.invalid/owner/repo.git"},
                 "integration_ref": REF,  # the run's own integration branch (hermes-agent-dkt.43)
                 "deploy_grant": grant, "epic_title": "The epic",
                 "required": [{"issue_id": "ep-1.1", "criteria": list(criteria)}]}
        with kb.write_txn(self.conn):
            self.conn.execute("UPDATE epic_runs SET terms = ? WHERE id = ?", (json.dumps(terms), self.run_id))

    def hand_off_with(self, files, rounds=5, **request):
        self.start_attempt()
        for rel, text in files.items():
            (self.checkout / rel).parent.mkdir(parents=True, exist_ok=True)
            (self.checkout / rel).write_text(text)
        saved = self.request(**request)
        assert saved["ok"], saved
        self.drive(rounds)
        return saved["handoff_id"]

    def actions(self, kind=None):
        return [a for a in runs.list_actions(self.conn, self.run_id) if kind is None or a["kind"] == kind]

    def final_checks(self):
        return [a for a in self.actions("verify") if rd.is_final_check(a["kind"], a["action_key"])]

    def run(self):
        return runs.get_run(self.conn, self.run_id)

    def question(self, prefix):
        return [q for q in runs.list_questions(self.conn, self.run_id) if q["question_key"].startswith(prefix)]

    def add_requirement(self, issue_id, *, integrated_sha=None):
        with kb.write_txn(self.conn):
            self.conn.execute("INSERT INTO epic_run_requirements (run_id, issue_id, status, integrated_sha, "
                              "created_at, updated_at) VALUES (?, ?, ?, ?, 0, 0)",
                              (self.run_id, issue_id, "integrated" if integrated_sha else "pending", integrated_sha))

    def commit_on_branch(self, *, remove=(), files=None):
        """A sibling's integration: a commit on the integration branch, and the run's head with it."""
        tmp = self.repo.parent / "sibling-commit"
        _git(self.repo, "worktree", "add", "-q", str(tmp), BRANCH)
        for rel in remove:
            _git(tmp, "rm", "-q", rel)
        for rel, text in (files or {}).items():
            (tmp / rel).write_text(text)
        _git(tmp, "add", "-A")
        _git(tmp, "commit", "-q", "-m", "sibling")
        sha = _git(tmp, "rev-parse", "HEAD").strip()
        _git(self.repo, "worktree", "remove", "--force", str(tmp))
        runs.set_expected_head(self.conn, self.run_id, sha)
        return sha


@pytest.fixture(autouse=True)
def installed(monkeypatch):
    saved_phases, saved_rules = dict(runs._PHASES), dict(runs._ACTION_RULES)
    saved_consumers, saved_hooks = dict(chat._CONSUMERS), dict(rd._DELIVERED_HOOKS)
    handoff.install()
    rv.install()
    chat.install()
    ri.install()
    rd.install()
    for module in (rv, ri, rd):
        monkeypatch.setattr(module, "open_context", LocalContext)
    monkeypatch.setattr(LocalContext, "preflight_error", None)
    monkeypatch.setattr(LocalContext, "commands", [])
    try:
        yield
    finally:
        for kind in ("publish", "deploy", "smoke"):
            DEFAULT_REGISTRY.unregister(kind)
            DEFAULT_OBSERVERS.unregister(kind)
        runs._PHASES.clear()
        runs._PHASES.update(saved_phases)
        runs._ACTION_RULES.clear()
        runs._ACTION_RULES.update(saved_rules)
        chat._CONSUMERS.clear()
        chat._CONSUMERS.update(saved_consumers)
        rd._DELIVERED_HOOKS.clear()
        rd._DELIVERED_HOOKS.update(saved_hooks)


@pytest.fixture
def adapters():
    a = Adapters()
    a.register()
    return a


@pytest.fixture
def world(conn, kanban_home, tmp_path, monkeypatch):
    w = DeliveryWorld(conn, kanban_home, tmp_path, monkeypatch)
    try:
        yield w
    finally:
        w.close()


@pytest.fixture
def delivered(monkeypatch):
    seen = []
    rd.register_delivered_hook("test", lambda ctx, payload: seen.append((ctx.run_id, payload)))
    return seen


# --------------------------------------------------------------------------
# Acceptance: publication is authorised only by checkout evidence
# --------------------------------------------------------------------------

def test_publication_waits_for_integration_and_publishes_the_integrated_sha(world, adapters, delivered):
    world.set_terms()
    world.drive(2)
    assert world.actions("publish") == [] and adapters.publisher.calls == []

    world.hand_off(FEATURE, rounds=5)
    head = world.head()
    assert world.ref() == head
    (publish,) = world.actions("publish")
    assert (publish["status"], publish["outcome"], publish["expected_head"]) == ("accepted", "succeeded", head)
    (req,) = adapters.publisher.calls
    assert (req.sha, req.ref, req.fork_branch) == (head, REF, BRANCH)
    # Its own integrate passed the checks and its probe on exactly this SHA: no final check needed.
    assert world.final_checks() == []
    # No deploy grant and no observation: the run ends at the open PR.
    assert adapters.deployer.calls == [] and world.run()["status"] == rd.DELIVERED
    ((_, payload),) = delivered
    assert (payload["sha"], payload["pr_url"], payload["deployed"]) == (head, "https://example.invalid/pr/7", False)


def test_an_issue_integrated_without_evidence_needs_the_final_combined_check(world, adapters):
    world.set_terms()
    world.add_requirement("ep-1.2")
    DEFAULT_REGISTRY.unregister("publish")  # hold publication so its order is visible
    world.hand_off(FEATURE, rounds=4)
    assert world.actions("publish") == []
    assert rd.publish_blockers(world.conn, world.run()) == ["ep-1.2 is not integrated"]

    head = world.head()
    with kb.write_txn(world.conn):  # recorded as integrated, with no integrate evidence behind it
        world.conn.execute("UPDATE epic_run_requirements SET status = 'integrated', integrated_sha = ? "
                           "WHERE run_id = ? AND issue_id = 'ep-1.2'", (head, world.run_id))
    adapters.register()
    world.drive(3)

    (final,) = world.final_checks()
    verdict = runs.action_result(final)
    assert (final["status"], verdict["passed"], verdict["sha"]) == ("accepted", True, head)
    assert verdict["probe_digest"] == world.shot.digest and verdict["issues"] == ["ep-1.1", "ep-1.2"]
    (publish,) = world.actions("publish")
    assert publish["id"] > final["id"] and runs.action_inputs(publish)["sha"] == head


def test_evidence_on_an_older_revision_does_not_authorise_a_failing_final_revision(world, adapters):
    world.set_terms()
    DEFAULT_REGISTRY.unregister("publish")
    world.hand_off(FEATURE, rounds=4)
    integrated = world.head()
    # A later integration removes the feature: its criterion fails on the final revision.
    final_sha = world.commit_on_branch(remove=["feature.txt"])
    adapters.register()
    world.drive(3)

    (final,) = world.final_checks()
    verdict = runs.action_result(final)
    assert (verdict["sha"], verdict["passed"]) == (final_sha, False)
    assert "feature" in verdict["failed"] or "check.sh" in verdict["failed"]
    # The publish reserved for the older SHA was withdrawn before anything ran it.
    assert adapters.publisher.calls == []
    (stale,) = world.actions("publish")
    assert (runs.action_inputs(stale)["sha"], stale["status"]) == (integrated, "rejected")
    (question,) = world.question("final_check_failed:")
    assert final_sha[:12] in question["body"] and world.run()["status"] == "active"


# --------------------------------------------------------------------------
# Acceptance: delivery completes only after staging probes and named observations for that SHA
# --------------------------------------------------------------------------

def test_delivery_completes_only_after_staging_probes_and_named_observations(world, adapters, delivered):
    world.set_terms(grant=True, criteria=(CHECKOUT, STAGING, OBSERVED))
    world.hand_off(FEATURE, rounds=6)
    head = world.head()

    assert [a["kind"] for a in world.actions() if a["kind"] in ("publish", "deploy", "smoke")] == [
        "publish", "deploy", "smoke"]
    (deploy,) = world.actions("deploy")
    (dreq,) = adapters.deployer.calls
    assert (dreq.sha, dreq.staging_target) == (head, TARGET)
    assert dreq.operation_id == runs.operation_id(world.run_id, deploy["action_key"])
    (sreq,) = adapters.smoker.calls
    assert sreq.sha == head and [p.criterion_id for p in sreq.probes] == ["ep-1.1#c2"]

    # Staging probes passed, but the named observation is still open: not delivered.
    (question,) = world.question("observation:")
    assert question["question_key"] == f"observation:{head}:ep-1.1#c3"
    assert head in question["body"] and question["issue_id"] == "ep-1.1" and question["kind"] == "observation"
    assert world.run()["status"] == "active" and delivered == []
    # The open observation does not block anything else: it is not a publication blocker.
    assert rd.publish_blockers(world.conn, world.run()) == []

    assert chat.answer_question(world.conn, world.run_id, "yes, it renders",
                                question_id=question["id"])["outcome"] == "applied"
    world.drive(1)
    run = world.run()
    assert (run["status"], run["ended_at"] is not None) == (rd.DELIVERED, True)
    ((_, payload),) = delivered
    assert payload["sha"] == payload["deployed_revision"] == head
    assert payload["operation_id"] == dreq.operation_id and payload["staging_target"] == TARGET
    assert [p["criterion_id"] for p in payload["staging_probes"]] == ["ep-1.1#c2"]
    assert [o["criterion_id"] for o in payload["observations"]] == ["ep-1.1#c3"]
    world.drive(1)
    assert len([e for e in runs.list_events(world.conn, world.run_id) if e["kind"] == rd.DELIVERED_EVENT]) == 1


def test_a_failed_smoke_leaves_delivery_open_and_names_the_revision_staging_runs(world, adapters, delivered):
    world.set_terms(grant=True, criteria=(CHECKOUT, STAGING, OBSERVED))
    adapters.smoker.revision = "0" * 40
    world.hand_off(FEATURE, rounds=6)

    assert world.run()["status"] == "active" and delivered == []
    assert world.question("observation:") == []  # nobody is asked to look at a broken staging
    (message,) = [m for m in world.conn.execute("SELECT * FROM epic_run_messages WHERE run_id = ?", (world.run_id,))
                  if m["message_id"].endswith(f"smoke_failed:{world.actions('smoke')[0]['id']}")]
    assert "0" * 40 in message["body"] and "Delivery stays open" in message["body"]
    world.drive(2)
    assert len(adapters.smoker.calls) == 1  # a smoke that ran and failed is not retried by itself


def test_an_unconfirmed_observation_leaves_delivery_open(world, adapters, delivered):
    world.set_terms(grant=False, criteria=(CHECKOUT, OBSERVED))
    world.hand_off(FEATURE, rounds=5)
    (question,) = world.question("observation:")
    chat.answer_question(world.conn, world.run_id, "no, it shows a blank page", question_id=question["id"])
    world.drive(2)
    assert world.run()["status"] == "active" and delivered == []
    assert any(e["kind"] == "observation_not_confirmed" for e in runs.list_events(world.conn, world.run_id))


def test_one_run_holds_the_staging_target_through_an_owner_observation(world, adapters, delivered):
    world.set_terms(grant=True, criteria=(CHECKOUT, OBSERVED))
    world.hand_off(FEATURE, rounds=6)
    assert len(adapters.deployer.calls) == 1 and world.question("observation:")

    # A second run, ready to deliver to the same staging target.
    other = _ready_run(world, "ep-2")
    world.drive(2)
    assert [r.run_id for r in adapters.publisher.calls] == [world.run_id, other]
    assert [r.run_id for r in adapters.deployer.calls] == [world.run_id]
    held = [json.loads(e["payload"]) for e in runs.list_events(world.conn, other) if e["kind"] == "staging_target_held"]
    assert held == [{"target": TARGET, "holder": world.run_id}]

    (question,) = world.question("observation:")
    chat.answer_question(world.conn, world.run_id, "confirmed", question_id=question["id"])
    # The second run deploys, then smokes the target (4.4: every deploy is smoked), then closes out (dkt.55).
    # Round count is not the guarantee (under load a closeout can take one more round); one deploy per run is.
    for _ in range(4):
        world.drive(2)
        if runs.get_run(world.conn, other)["status"] == rd.DELIVERED:
            break
    assert world.run()["status"] == rd.DELIVERED
    assert [r.run_id for r in adapters.deployer.calls] == [world.run_id, other]
    assert runs.get_run(world.conn, other)["status"] == rd.DELIVERED


def _ready_run(world, epic_id: str) -> str:
    """A run whose one required issue is integrated with evidence on its head, delivering to TARGET."""
    terms = {"repo": {"path": str(world.repo), "fork_branch": f"{BRANCH}-2", "staging_target": TARGET},
             "integration_ref": f"refs/heads/{BRANCH}-2",  # its own branch (hermes-agent-dkt.43)
             "deploy_grant": True, "required": [{"issue_id": f"{epic_id}.1", "criteria": []}]}
    run_id = runs.create_run(world.conn, epic_id=epic_id, base_sha=world.base, repo=str(world.repo), terms=terms)
    shot = snap.freeze_snapshot(world.conn, run_id, board_root=world.home, repo=world.repo,
                                change_dir=world.repo / "openspec" / "changes" / "demo",
                                check_paths=["scripts/check.sh"], check_commands=[CHECK],
                                required_set=[{"issue_id": f"{epic_id}.1", "criteria": []}])
    world.monkeypatch.setattr(world, "close", _also_unseal(world.close, shot.path))
    with kb.write_txn(world.conn):
        world.conn.execute("INSERT INTO epic_run_requirements (run_id, issue_id, status, integrated_sha, created_at, "
                           "updated_at) VALUES (?, ?, 'integrated', ?, 0, 0)", (run_id, f"{epic_id}.1", world.base))
        world.conn.execute(
            "INSERT INTO epic_run_actions (run_id, action_key, kind, status, expected_head, inputs, outcome, result, "
            "reserved_at, settled_at) VALUES (?, 'integrate:x', 'integrate', 'accepted', ?, ?, 'succeeded', ?, 0, 0)",
            (run_id, world.base, json.dumps({"issue_id": f"{epic_id}.1", "probe_digest": shot.digest}),
             json.dumps({"status": ri.INTEGRATED, "new_sha": world.base})))
    return run_id


def _also_unseal(close, path):
    def wrapped():
        close()
        _restore_writable(path)
    return wrapped


# --------------------------------------------------------------------------
# Acceptance: follow-ups do not block
# --------------------------------------------------------------------------

def test_an_open_follow_up_does_not_block_delivery_and_is_listed(world, adapters, delivered):
    world.set_terms()
    handoff_id = world.hand_off_with(FEATURE, discoveries=[{"text": "tidy the feature's logging"}])
    item = f"{handoff_id}.d1"
    # Not yet filed (the discoveries phase files it): delivery waits for it to be settled.
    assert world.actions("publish") == []
    assert rd.publish_blockers(world.conn, world.run()) == [
        f"discoveries {item} of handoff {handoff_id} are not yet filed or asked"]

    with kb.write_txn(world.conn):  # filed in Beads as an open follow-up (bead 3.4's filing)
        world.conn.execute(
            "INSERT INTO epic_run_discoveries (discovery_id, run_id, handoff_id, item_id, task_id, issue_id, kind, "
            "status, text, beads_id, created_at) VALUES (?, ?, ?, ?, ?, 'ep-1.1', 'follow_up', 'filed', ?, 'bd-77', 0)",
            (f"{handoff_id}:{item}", world.run_id, handoff_id, item, world.task_id, "tidy the feature's logging"))
        # A new-obligation question names no issue: the run carries on without it.
        runs.record_question(world.conn, world.run_id, "discovery:x", "Should it join?", kind="new_obligation")
    world.drive(2)

    assert world.run()["status"] == rd.DELIVERED
    ((_, payload),) = delivered
    assert payload["follow_ups"] == [{"discovery_id": f"{handoff_id}:{item}", "beads_id": "bd-77",
                                      "text": "tidy the feature's logging"}]
    assert runs.action_inputs(world.actions("publish")[0])["follow_ups"] == ["bd-77"]


# --------------------------------------------------------------------------
# Acceptance: a requirement closed elsewhere triggers a question
# --------------------------------------------------------------------------

@pytest.mark.parametrize("answer, final_check", [("drop it", False), ("verify", True)])
def test_a_requirement_closed_elsewhere_triggers_a_question(world, adapters, delivered, answer, final_check):
    world.set_terms()
    world.add_requirement("ep-1.2")
    with kb.write_txn(world.conn):  # the run's claim found ep-1.2 closed in Beads by someone else
        claim = world.conn.execute(
            "INSERT INTO epic_run_actions (run_id, action_key, kind, status, inputs, outcome, result, reserved_at, "
            "settled_at) VALUES (?, 'claim:issue:1:ep-1.2', 'claim', 'accepted', ?, 'failed', ?, 0, 0)",
            (world.run_id, json.dumps({"issue_id": "ep-1.2"}),
             json.dumps({"outcome": "failed", "issue_id": "ep-1.2", "status": "closed"}))).lastrowid
    world.hand_off(FEATURE, rounds=5)

    (question,) = world.question("closed_elsewhere:")
    assert question["question_key"] == f"closed_elsewhere:ep-1.2:{claim}"
    assert question["issue_id"] == "ep-1.2" and "verify it" in question["body"] and "drop it" in question["body"]
    assert world.actions("publish") == [] and delivered == []
    world.drive(2)
    assert len(world.question("closed_elsewhere:")) == 1  # asked once

    chat.answer_question(world.conn, world.run_id, answer, question_id=question["id"])
    world.drive(4)  # one more round for the closeout (hermes-agent-dkt.55)
    assert bool(world.final_checks()) is final_check
    assert world.run()["status"] == rd.DELIVERED
    ((_, payload),) = delivered
    if final_check:
        assert payload["required"] == ["ep-1.1", "ep-1.2"]
        assert runs.action_result(world.final_checks()[0])["issues"] == ["ep-1.1", "ep-1.2"]
    else:
        assert (payload["required"], payload["dropped"]) == (["ep-1.1"], ["ep-1.2"])


# --------------------------------------------------------------------------
# A verify-elsewhere prerequisite releases its dependants (hermes-agent-dkt.50)
# --------------------------------------------------------------------------

def _closed_elsewhere_prerequisite(world) -> tuple[str, int]:
    """ep-1.0 is a prerequisite of the world's issue ep-1.1, and the run's claim found it closed in
    Beads by someone else. Returns ep-1.0's card and the closed-elsewhere question. The verification
    image is configured: the early check runs before any handoff names one."""
    world.monkeypatch.setattr(handoff, "_kanban_config", lambda: {"run_verify": {"image": "img"}})
    world.set_terms()
    terms = json.loads(world.run()["terms"])
    terms["required"] = [{"issue_id": "ep-1.0", "criteria": []},
                         {"issue_id": "ep-1.1", "criteria": [CHECKOUT], "depends_on": ["ep-1.0"]}]
    with kb.write_txn(world.conn):
        world.conn.execute("UPDATE epic_runs SET terms = ? WHERE id = ?", (json.dumps(terms), world.run_id))
    world.add_requirement("ep-1.0")
    prerequisite = create_run_card(world.conn, run_id=world.run_id, issue_id="ep-1.0", title="ep-1.0",
                                   assignee="worker")
    kb.link_tasks(world.conn, prerequisite, world.task_id)  # the board carries the Beads dependency
    with kb.write_txn(world.conn):
        world.conn.execute(
            "INSERT INTO epic_run_actions (run_id, action_key, kind, status, inputs, outcome, result, reserved_at, "
            "settled_at) VALUES (?, 'claim:issue:1:ep-1.0', 'claim', 'accepted', ?, 'failed', ?, 0, 0)",
            (world.run_id, json.dumps({"issue_id": "ep-1.0"}),
             json.dumps({"outcome": "failed", "issue_id": "ep-1.0", "status": "closed"})))
    world.drive(2)
    (question,) = world.question("closed_elsewhere:ep-1.0:")
    assert release.readiness(world.conn, world.run_id)["ep-1.1"]["waiting_on"] == ["ep-1.0 is not integrated yet"]
    assert adm.check_claim(world.conn, world.task_id).reason == adm.DEPENDENCY
    return prerequisite, question["id"]


def _early_checks(world, issue="ep-1.0"):
    return [a for a in world.final_checks() if a["action_key"].startswith(f"{rd.ELSEWHERE_CHECK_PREFIX}{issue}:")]


def test_a_dependant_of_a_verify_elsewhere_prerequisite_is_ready_once_its_verification_passes(
        world, adapters, delivered):
    prerequisite, question_id = _closed_elsewhere_prerequisite(world)
    head = world.head()

    # The owner answers "verify": the answer is consumed, and the early check is reserved, not run yet.
    chat.answer_question(world.conn, world.run_id, "verify", question_id=question_id)
    runs.run_step(world.conn)
    runs.run_step(world.conn)
    assert world.conn.execute("SELECT status FROM epic_run_requirements WHERE run_id = ? AND issue_id = 'ep-1.0'",
                              (world.run_id,)).fetchone()[0] == rd.VERIFY_ELSEWHERE
    assert kb.get_task(world.conn, prerequisite).status == "archived"
    (early,) = _early_checks(world)
    assert early["status"] == "reserved" and early["action_key"] == f"{rd.ELSEWHERE_CHECK_PREFIX}ep-1.0:{head}:1"
    # Not before its verification passes: the dependant still waits, by every path.
    assert release.readiness(world.conn, world.run_id)["ep-1.1"]["waiting_on"] == [
        "ep-1.0 was closed outside the run and its verification has not passed yet"]
    kb.recompute_ready(world.conn)
    assert world.task().status == "todo"
    assert adm.check_claim(world.conn, world.task_id).reason == adm.DEPENDENCY
    assert rco.prerequisites(world.conn, world.task_id, world.run_id) == [
        {"issue_id": "ep-1.0", "task_id": prerequisite, "integrated_sha": None}]

    # The early check runs the checks and ep-1.0's probes on the head, and passes: ep-1.1 is released.
    world.drive(1)
    (early,) = _early_checks(world)
    verdict = runs.action_result(early)
    assert (early["status"], verdict["passed"], verdict["sha"], verdict["issues"]) == ("accepted", True, head,
                                                                                       ["ep-1.0"])
    assert rd.verified_elsewhere(world.conn, world.run(), "ep-1.0") == [head]
    assert release.readiness(world.conn, world.run_id)["ep-1.1"] == {"ready": True, "waiting_on": []}
    kb.recompute_ready(world.conn)
    assert world.task().status == "ready"
    assert adm.check_claim(world.conn, world.task_id) is None
    assert rco.prerequisites(world.conn, world.task_id, world.run_id) == [
        {"issue_id": "ep-1.0", "task_id": prerequisite, "integrated_sha": head}]
    assert world.actions("publish") == []  # the early check authorises nothing

    # The released dependant runs and integrates; the full final check covers both, and the run delivers.
    world.hand_off(FEATURE, rounds=6)  # one more round for the closeout (hermes-agent-dkt.55)
    final = [a for a in world.final_checks() if a not in _early_checks(world)]
    assert final and sorted(runs.action_result(final[-1])["issues"]) == ["ep-1.0", "ep-1.1"]
    assert world.run()["status"] == rd.DELIVERED
    ((_, payload),) = delivered
    assert sorted(payload["required"]) == ["ep-1.0", "ep-1.1"]


def test_a_failing_verification_keeps_the_dependant_waiting_and_asks_once(world, adapters):
    _, question_id = _closed_elsewhere_prerequisite(world)
    broken = world.advance_branch({"tests/test_broken.sh": "exit 3\n"})  # the head now fails the checks

    chat.answer_question(world.conn, world.run_id, "verify it", question_id=question_id)
    world.drive(3)
    (early,) = _early_checks(world)
    assert runs.action_result(early)["passed"] is False and runs.action_inputs(early)["sha"] == broken
    (asked,) = world.question("verify_elsewhere_failed:")
    assert asked["question_key"] == f"verify_elsewhere_failed:ep-1.0:{broken}" and asked["issue_id"] == "ep-1.0"
    assert rd.verified_elsewhere(world.conn, world.run(), "ep-1.0") == []
    assert release.readiness(world.conn, world.run_id)["ep-1.1"]["ready"] is False
    kb.recompute_ready(world.conn)
    assert world.task().status == "todo"
    assert adm.check_claim(world.conn, world.task_id).reason == adm.DEPENDENCY

    world.drive(2)
    assert len(_early_checks(world)) == 1 and len(world.question("verify_elsewhere_failed:")) == 1


# --------------------------------------------------------------------------
# Acceptance: a staging probe without a grant is raised at confirmation, end to end
# --------------------------------------------------------------------------

def test_a_staging_probe_without_a_grant_is_raised_at_confirmation_and_holds_end_to_end(conn, tmp_path):
    from gateway.epic_run_executor import EpicRunExecutor
    from hermes_cli import kanban_epic_run_start as start
    from tests.hermes_cli.test_kanban_epic_run_start import ORIGIN, FakeReader, _issue, _kwargs, _probe

    reader = FakeReader([_issue("bd-1")])
    criteria = {"bd-1": [{"criterion": "staging serves it", "probe": _probe("staging")}]}
    kw = _kwargs(tmp_path, reader, criteria=criteria, deploy_grant=False, staging_target=TARGET)
    board_root = str(snap.board_root_for_db(kb.kanban_db_path()))
    proposal = start.build_proposal(**kw)
    assert [q["key"] for q in proposal["unresolved"] if q["blocking"]] == ["staging_without_grant:bd-1#c1"]
    with pytest.raises(start.StartRefused) as refused:
        start.confirm_start(conn, confirmed_digest=proposal["digest"], origin=ORIGIN, board_root=board_root, **kw)
    assert refused.value.reason == "unresolved"
    assert conn.execute("SELECT COUNT(*) FROM epic_runs").fetchone()[0] == 0  # nothing ran, nothing to deploy

    # The owner grants the staging deploy: the staging probe now reaches the smoke for that SHA.
    kw["deploy_grant"] = True
    granted = start.build_proposal(**kw)
    run_id = start.confirm_start(conn, confirmed_digest=granted["digest"], origin=ORIGIN, board_root=board_root, **kw)
    head = runs.get_run(conn, run_id)["expected_head"]
    shot = snap.get_snapshot(conn, run_id)
    with kb.write_txn(conn):  # bd-1 integrated with its evidence on the head (4.1's records)
        conn.execute("UPDATE epic_run_requirements SET status = 'integrated', integrated_sha = ? WHERE run_id = ?",
                     (head, run_id))
        conn.execute(
            "INSERT INTO epic_run_actions (run_id, action_key, kind, status, expected_head, inputs, outcome, result, "
            "reserved_at, settled_at) VALUES (?, 'integrate:x', 'integrate', 'accepted', ?, ?, 'succeeded', ?, 0, 0)",
            (run_id, head, json.dumps({"issue_id": "bd-1", "probe_digest": shot.digest}),
             json.dumps({"status": ri.INTEGRATED, "new_sha": head})))
    adapters = Adapters()
    adapters.register()
    executor = EpicRunExecutor(lambda: [kb.DEFAULT_BOARD])
    try:
        for _ in range(4):
            runs.run_step(conn)
            executor.poll_once()
            assert executor.wait_idle(30)
        runs.run_step(conn)
    finally:
        executor.shutdown(wait=True)
        _restore_writable(shot.path)
    assert [(r.sha, r.staging_target) for r in adapters.deployer.calls] == [(head, TARGET)]
    (smoke,) = adapters.smoker.calls
    assert [(p.criterion_id, p.command) for p in smoke.probes] == [("bd-1#c1", "scripts/run_tests.sh tests/x")]
    assert runs.get_run(conn, run_id)["status"] == rd.DELIVERED


# --------------------------------------------------------------------------
# The handler contract
# --------------------------------------------------------------------------

def test_a_lost_deploy_acknowledgement_is_observed_not_repeated(world, adapters, delivered, monkeypatch):
    monkeypatch.setattr(runs, "OBSERVE_RETRY_SECONDS", 0)
    world.set_terms(grant=True)
    adapters.deployer.lose_ack, adapters.deployer.visible = True, False
    world.hand_off(FEATURE, rounds=6)

    (deploy,) = world.actions("deploy")
    assert deploy["status"] == "unknown" and world.run()["status"] == "active"
    assert adapters.deployer.observed  # staging still shows the old revision: pending, not repeated
    assert len(adapters.deployer.calls) == 1

    adapters.deployer.visible = True
    world.drive(3)
    (deploy,) = world.actions("deploy")
    assert (deploy["status"], deploy["outcome"]) == ("accepted", "succeeded")
    assert len(adapters.deployer.calls) == 1  # never redeployed under a new operation ID
    observed_op = adapters.deployer.observed[-1].operation_id
    assert observed_op == adapters.deployer.calls[0].operation_id
    assert world.run()["status"] == rd.DELIVERED


def test_handlers_map_adapter_results_failures_and_unknowns():
    action = ExecutorAction(id=1, board="b", run_id="er_1", kind="deploy", key="deploy:abc:1", expected_head="abc",
                            inputs={"sha": "abc", "staging_target": TARGET}, attempt=1)
    deployer = FakeDeployer()
    outcome = gwd.make_deploy_handler(deployer)(action)
    assert (outcome.outcome, outcome.result) == ("succeeded", {
        "deployed_revision": "abc", "operation_id": "er_1/deploy:abc:1", "staging_target": TARGET, "repeated": False,
        "target_operation_id": None})

    class Refusing(FakeDeployer):
        def deploy(self, req):
            raise gwd.DeliveryFailed("staging refused the revision")

        def observe(self, req):
            raise gwd.DeliveryFailed("not applied")

    assert gwd.make_deploy_handler(Refusing())(action).outcome == "failed"
    deployer.lose_ack = True
    with pytest.raises(RuntimeError):  # the executor records an exception as unknown
        gwd.make_deploy_handler(deployer)(action)

    target = ObservedAction(id=1, board="b", run_id="er_1", kind="deploy", key="deploy:abc:1", expected_head="abc",
                            inputs={"sha": "abc", "staging_target": TARGET}, round=1)
    deployer.visible = False
    assert gwd.make_deploy_observer(deployer)(target).verdict == "pending"
    deployer.visible = True
    assert gwd.make_deploy_observer(deployer)(target).verdict == "succeeded"
    assert gwd.make_deploy_observer(Refusing())(target).verdict == "failed"

    smoke = gwd.make_smoke_handler(FakeSmoker())(ExecutorAction(
        id=2, board="b", run_id="er_1", kind="smoke", key="smoke:abc:1", expected_head="abc",
        inputs={"sha": "abc", "staging_target": TARGET, "probes": [{"criterion_id": "c2", "issue_id": "i"}]}, attempt=1))
    assert smoke.result == {"revision": "abc", "probes": [{"criterion_id": "c2", "passed": True, "detail": ""}],
                            "passed": True}
    publish = gwd.make_publish_handler(FakePublisher())(ExecutorAction(
        id=3, board="b", run_id="er_1", kind="publish", key="publish:abc:1", expected_head="abc",
        inputs={"sha": "abc", "fork_branch": "epic/x", "ref": "refs/heads/epic/x"}, attempt=1))
    assert publish.result == {"published_ref": "refs/heads/epic/x", "published_sha": "abc",
                              "pr_url": "https://example.invalid/pr/7", "pr_number": 7, "no_pr_reason": None}


def test_the_gateway_install_without_adapters_registers_the_phase_and_no_handler():
    runs.unregister_run_phase(rd.PHASE_NAME)
    gwd.install()  # what the gateway does at startup until bead 4.4 passes the real adapters
    assert rd.PHASE_NAME in runs._PHASES
    assert not {"publish", "deploy", "smoke"} & DEFAULT_REGISTRY.kinds()  # those actions stay reserved
