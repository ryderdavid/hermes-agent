"""Private combined build and compare-and-swap integration (hermes-agent-dkt.21, task 4.1).

Spec: beads-epic-runner design Decision 8; requirement "Integration moves the branch only after it
passes". These tests drive the real run step, executor, clone, gate and ``git update-ref`` on a
disposable repository, with the local stand-in for the sealed container from the verification tests.
"""

from __future__ import annotations

import json
import subprocess

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_epic_runs as runs
from hermes_cli import kanban_run_handoff as handoff
from hermes_cli import kanban_run_integrate as ri
from hermes_cli import kanban_run_verify as rv
from hermes_cli.kanban_epic_run_beads_claims import beads_issue_id
from hermes_cli.kanban_run_cards import run_membership
from tests.hermes_cli.test_kanban_run_verify import LocalContext, VerifyWorld
from tests.hermes_cli.test_kanban_run_verify import conn, kanban_home  # fixtures
from tests.hermes_cli.test_kanban_run_worker import _git, add_worktree

pytestmark = pytest.mark.usefixtures("epic_beads_healthy")

BRANCH = "integration"
REF = f"refs/heads/{BRANCH}"
FEATURE = {"feature.txt": "feature\n", "tests/test_feature.sh": "test -f feature.txt\n"}


class IntegrateWorld(VerifyWorld):
    """The verification world, with the run's own integration branch named in its terms (the fork
    branch is a different one: the run never integrates onto it)."""

    def __init__(self, *args):
        super().__init__(*args)
        _git(self.repo, "branch", BRANCH, self.base)
        with kb.write_txn(self.conn):
            self.conn.execute("UPDATE epic_runs SET terms = ? WHERE id = ?", (json.dumps(
                {"repo": {"path": str(self.repo), "fork_branch": "fork"}, "integration_ref": REF}), self.run_id))
        self._siblings = 0

    def ref(self) -> str:
        return _git(self.repo, "rev-parse", REF).strip()

    def head(self) -> str:  # the run's expected head
        return runs.get_run(self.conn, self.run_id)["expected_head"]

    def advance_branch(self, files: dict[str, str]) -> str:
        """A sibling's integration: a commit on the integration branch, and the run's head with it."""
        self._siblings += 1
        tmp = self.repo.parent / f"sibling-{self._siblings}"
        _git(self.repo, "worktree", "add", "-q", str(tmp), BRANCH)
        for rel, text in files.items():
            (tmp / rel).parent.mkdir(parents=True, exist_ok=True)
            (tmp / rel).write_text(text)
        _git(tmp, "add", "-A")
        _git(tmp, "commit", "-q", "-m", f"sibling {self._siblings}")
        sha = _git(tmp, "rev-parse", "HEAD").strip()
        _git(self.repo, "worktree", "remove", "--force", str(tmp))
        runs.set_expected_head(self.conn, self.run_id, sha)
        return sha

    def integrate_actions(self):
        return [a for a in runs.list_actions(self.conn, self.run_id) if a["kind"] == "integrate"]

    def repairs(self):
        return ri.repair_cards(self.conn, self.run_id)

    def events(self, kind, task_id=None):
        if task_id is not None:
            return super().events(kind, task_id)
        return [json.loads(e["payload"] or "null") for e in runs.list_events(self.conn, self.run_id)
                if e["kind"] == kind]


@pytest.fixture(autouse=True)
def installed(monkeypatch):
    saved_phases, saved_rules = dict(runs._PHASES), dict(runs._ACTION_RULES)
    saved_hooks = dict(ri._INTEGRATED_HOOKS)
    handoff.install()
    rv.install()
    ri.install()
    monkeypatch.setattr(rv, "open_context", LocalContext)
    monkeypatch.setattr(ri, "open_context", LocalContext)
    monkeypatch.setattr(LocalContext, "preflight_error", None)
    monkeypatch.setattr(LocalContext, "commands", [])
    try:
        yield
    finally:
        runs._PHASES.clear()
        runs._PHASES.update(saved_phases)
        runs._ACTION_RULES.clear()
        runs._ACTION_RULES.update(saved_rules)
        ri._INTEGRATED_HOOKS.clear()
        ri._INTEGRATED_HOOKS.update(saved_hooks)


@pytest.fixture
def world(conn, kanban_home, tmp_path, monkeypatch):
    w = IntegrateWorld(conn, kanban_home, tmp_path, monkeypatch)
    try:
        yield w
    finally:
        w.close()


@pytest.fixture
def merges(monkeypatch):
    """Counts the private combined builds."""
    calls = []
    real = ri._combine

    def counting(*args, **kwargs):
        calls.append(args[1:3])
        return real(*args, **kwargs)

    monkeypatch.setattr(ri, "_combine", counting)
    return calls


def _accepted_with_integrate_reserved(world, files) -> str:
    """Commit, stamp and verify; the step that accepts the handoff reserves the integrate."""
    handoff_id = world.hand_off(files, rounds=2)
    assert world.row(handoff_id)["status"] == handoff.ACCEPTED
    assert [a["status"] for a in world.integrate_actions()] == ["reserved"]
    return handoff_id


def _crash_mid_integrate(world, *, run_it: bool):
    """A gateway that claimed the integrate and died: with ``run_it`` it got as far as the
    compare-and-swap, but never recorded the result."""
    (claimed,) = runs.claim_actions(world.conn, executor_id="exec-dead", kinds=["integrate"])
    if run_it:
        outcome, result, _ = ri.run_integration(runs.action_inputs(claimed), run_id=world.run_id,
                                                action_id=claimed["id"])
        assert (outcome, result["status"]) == ("succeeded", ri.INTEGRATED)
        return claimed, result
    return claimed, None


# --------------------------------------------------------------------------
# Integration by compare-and-swap
# --------------------------------------------------------------------------

def test_a_passing_candidate_advances_the_ref_and_the_card_becomes_done(world, merges):
    seen = []
    ri.register_integrated_hook("test", lambda ctx, row, sha: seen.append((row["handoff_id"], row["status"], sha)))
    handoff_id = world.hand_off(FEATURE)

    row = world.row(handoff_id)
    candidate = row["candidate_commit"]
    assert row["status"] == handoff.INTEGRATED, (row["status"], row["reason"])
    assert world.task().status == "done"
    # The candidate descends from the head: a fast-forward to it, after the combined checks.
    assert world.ref() == candidate == world.head()
    req = world.conn.execute("SELECT status, integrated_sha FROM epic_run_requirements WHERE task_id = ?",
                             (world.task_id,)).fetchone()
    assert (req["status"], req["integrated_sha"]) == ("integrated", candidate)
    (action,) = world.integrate_actions()
    assert (action["status"], action["outcome"]) == ("accepted", "succeeded")
    assert action["expected_head"] == world.base
    assert _git(world.repo, "rev-parse", ri.proposal_ref(world.run_id, action["id"])).strip() == candidate
    assert seen == [(handoff_id, handoff.INTEGRATED, candidate)]
    assert len(merges) == 1
    # The combined checks ran on the combined commit, in the verification context.
    assert any("check.sh" in c for c, _ in LocalContext.commands[-2:])


def test_a_sibling_on_the_branch_gives_a_merge_commit_that_keeps_both(world):
    sibling = world.advance_branch({"other.txt": "other\n"})
    handoff_id = world.hand_off(FEATURE)
    row = world.row(handoff_id)
    assert row["status"] == handoff.INTEGRATED, (row["status"], row["reason"])
    merged = world.ref()
    assert merged == world.head() not in (sibling, row["candidate_commit"])
    assert _git(world.repo, "rev-list", "--parents", "-n", "1", merged).split()[1:] == [sibling, row["candidate_commit"]]
    assert ri.INTEGRATE_TRAILER in _git(world.repo, "log", "-1", "--format=%B", merged)
    # The private build never touched the repository's working tree or its current branch.
    assert _git(world.repo, "status", "--porcelain", "--untracked-files=no").strip() == ""
    assert _git(world.repo, "symbolic-ref", "--short", "HEAD").strip() == "main"


# --------------------------------------------------------------------------
# Acceptance: a failing combined check leaves the ref unmoved
# --------------------------------------------------------------------------

def test_a_failing_combined_check_leaves_the_ref_unmoved(world):
    # The candidate alone passes; combined with the sibling's new test it fails.
    sibling = world.advance_branch({"tests/test_sibling.sh": "test ! -f feature.txt\n"})
    handoff_id = world.hand_off(FEATURE)

    assert world.ref() == sibling == world.head()
    row = world.row(handoff_id)
    assert row["status"] == handoff.ACCEPTED and world.task().status == "review"
    (action,) = world.integrate_actions()
    result = runs.action_result(action)
    assert (action["status"], result["status"]) == ("accepted", ri.CHECKS_FAILED)
    assert result["new_sha"] is None and "check.sh" in result["failed"]
    assert _git(world.repo, "for-each-ref", "refs/hermes-epic/").strip() == ""  # nothing proposed
    (repair,) = world.repairs()
    assert repair["repair_of"] == "ep-1.1"
    assert world.events(ri.REPAIR_EVENT)[0]["status"] == ri.CHECKS_FAILED

    world.drive(3)  # later ticks: the same candidate on the same head is not tried again
    assert len(world.integrate_actions()) == 1 and world.ref() == sibling


# --------------------------------------------------------------------------
# Acceptance: a crash after the ref moved is recorded as success without a second merge
# --------------------------------------------------------------------------

def test_a_crash_after_the_ref_moved_is_recorded_as_success_without_a_second_merge(world, merges):
    sibling = world.advance_branch({"other.txt": "other\n"})
    handoff_id = _accepted_with_integrate_reserved(world, FEATURE)
    claimed, result = _crash_mid_integrate(world, run_it=True)
    merged = result["new_sha"]
    assert world.ref() == merged and world.head() == sibling  # moved, but not recorded

    step = runs.run_step(world.conn, startup=True)  # the restart
    assert claimed["id"] in step.unknown
    world.drive(2)

    assert len(merges) == 1  # no second merge
    (action,) = world.integrate_actions()
    assert (action["status"], action["outcome"]) == ("accepted", "succeeded")
    observed = runs.action_result(action)["observation"]
    assert observed["recovered"] is True and observed["new_sha"] == merged
    assert world.ref() == merged == world.head()
    assert world.row(handoff_id)["status"] == handoff.INTEGRATED and world.task().status == "done"
    assert world.events(ri.INTEGRATED_EVENT)[0]["recovered"] is True


def test_a_crash_before_the_ref_moved_is_retried(world, merges):
    world.advance_branch({"other.txt": "other\n"})
    handoff_id = _accepted_with_integrate_reserved(world, FEATURE)
    _crash_mid_integrate(world, run_it=False)

    runs.run_step(world.conn, startup=True)
    world.drive(3)

    first, second = world.integrate_actions()
    assert (first["outcome"], runs.action_result(first)["observation"]["not_applied"]) == ("failed", True)
    assert (second["status"], runs.action_result(second)["status"]) == ("accepted", ri.INTEGRATED)
    assert len(merges) == 1
    assert world.ref() == world.head() == runs.action_result(second)["new_sha"]
    assert world.row(handoff_id)["status"] == handoff.INTEGRATED


@pytest.mark.parametrize("crashed", [False, True], ids=["at-the-swap", "after-a-crash"])
def test_a_ref_at_another_sha_is_held_with_a_question(world, crashed):
    handoff_id = _accepted_with_integrate_reserved(world, FEATURE)
    if crashed:
        _crash_mid_integrate(world, run_it=False)
    foreign = world.advance_branch({"foreign.txt": "someone else\n"})
    runs.set_expected_head(world.conn, world.run_id, world.base)  # the run never saw it
    if crashed:
        runs.run_step(world.conn, startup=True)
    world.drive(3)

    assert world.ref() == foreign and world.head() == world.base
    (action,) = world.integrate_actions()
    assert runs.action_result(action).get("observation", runs.action_result(action))["status"] == ri.FOREIGN_HEAD
    (question,) = [q for q in runs.list_questions(world.conn, world.run_id)
                   if q["question_key"].startswith(ri.HELD_QUESTION_PREFIX)]
    assert foreign in question["body"]
    assert world.row(handoff_id)["status"] == handoff.ACCEPTED and world.repairs() == []


# --------------------------------------------------------------------------
# Acceptance: a repeated conflict yields one repair card
# --------------------------------------------------------------------------

CONFLICTING = {**FEATURE, "tests/test_base.sh": "echo candidate-ok\n"}


def test_a_repeated_conflict_yields_one_repair_card(world):
    sibling = world.advance_branch({"tests/test_base.sh": "echo sibling-ok\n"})
    handoff_id = world.hand_off(CONFLICTING)

    assert world.ref() == sibling == world.head()
    (action,) = world.integrate_actions()
    result = runs.action_result(action)
    assert (result["status"], result["conflict_paths"]) == (ri.CONFLICT, ["tests/test_base.sh"])
    (repair,) = world.repairs()
    assert world.row(handoff_id)["status"] == handoff.ACCEPTED and world.task().status == "review"

    world.drive(3)  # the conflict stays on later ticks: no new integrate, no new card
    assert len(world.integrate_actions()) == 1

    # The same conflict seen again (another round on the same head) finds the same card.
    with kb.write_txn(world.conn):
        ctx = runs.RunStepContext(conn=world.conn, run=runs.get_run(world.conn, world.run_id),
                                  now=runs._now(), startup=False, result=runs.RunStepResult())
        ctx.reserve("integrate", inputs=runs.action_inputs(action),
                    key=f"integrate:{handoff_id}:{sibling}:2")
    world.drive(2)

    assert [runs.action_result(a)["status"] for a in world.integrate_actions()] == [ri.CONFLICT, ri.CONFLICT]
    first, again = world.events(ri.REPAIR_EVENT)
    assert (first["created"], again["created"]) == (True, False)
    assert first["repair_task_id"] == again["repair_task_id"] == repair["task_id"]
    assert [r["task_id"] for r in world.repairs()] == [repair["task_id"]]
    assert world.conn.execute("SELECT COUNT(*) FROM tasks WHERE title LIKE 'Repair integration%'").fetchone()[0] == 1
    assert world.ref() == sibling


def test_the_repair_card_is_a_run_card_and_its_integration_completes_the_original(world):
    sibling = world.advance_branch({"tests/test_base.sh": "echo sibling-ok\n"})
    original = world.hand_off(CONFLICTING)
    (repair,) = world.repairs()
    repair_task = repair["task_id"]
    member = run_membership(world.conn, repair_task)
    assert (member["run_id"], member["issue_id"]) == (world.run_id, repair["issue_id"])
    assert repair["issue_id"].startswith("ep-1.1" + ri.REPAIR_MARK)
    assert beads_issue_id(world.conn, world.run_id, repair["issue_id"]) == "ep-1.1"
    card = kb.get_task(world.conn, repair_task)
    assert card.status == "ready" and world.row(original)["candidate_commit"] in card.body

    # The repair worker: a checkout at the integration head, the candidate merged and resolved.
    original_task = world.task_id
    world.task_id, world.checkout = repair_task, add_worktree(world.repo, "repair", sibling)
    world.start_attempt()
    subprocess.run(["git", "-C", str(world.checkout), "merge", "--no-commit", "--no-ff",
                    world.row(original)["candidate_commit"]], capture_output=True, check=False)
    (world.checkout / "tests" / "test_base.sh").write_text("echo resolved-ok\n")
    saved = world.request()
    assert saved["ok"], saved
    world.drive(4)

    fixed = world.row(saved["handoff_id"])
    assert fixed["status"] == handoff.INTEGRATED, (fixed["status"], fixed["reason"])
    merged = world.ref()
    assert merged == world.head() == fixed["candidate_commit"]
    assert world.row(original)["status"] == handoff.INTEGRATED
    assert kb.get_task(world.conn, original_task).status == "done"
    assert kb.get_task(world.conn, repair_task).status == "done"
    shas = {r["integrated_sha"] for r in world.conn.execute(
        "SELECT integrated_sha FROM epic_run_requirements WHERE run_id = ?", (world.run_id,))}
    assert shas == {merged}
    # The original's change and the sibling's are both in the integrated revision.
    assert _git(world.repo, "merge-base", "--is-ancestor", world.row(original)["candidate_commit"], merged) == ""
    assert _git(world.repo, "merge-base", "--is-ancestor", sibling, merged) == ""


# --------------------------------------------------------------------------
# hermes-agent-dkt.43: integration never moves a checked-out branch; settled proposal refs go
# --------------------------------------------------------------------------

def _held_questions(world):
    return [q for q in runs.list_questions(world.conn, world.run_id)
            if q["question_key"].startswith(ri.HELD_QUESTION_PREFIX) and q["status"] == "pending"]


def _free_and_answer(world, checkout):
    from hermes_cli.kanban_epic_run_chat import answer_question
    _git(world.repo, "worktree", "remove", "--force", str(checkout))
    (question,) = _held_questions(world)
    assert answer_question(world.conn, world.run_id, "freed it", question_id=question["id"])["outcome"] == "applied"


def _proposals(world) -> set[int]:
    return set(ri.branches.proposal_refs(str(world.repo / ".git"), world.run_id))


def test_integration_never_moves_a_checked_out_branch(world, merges):
    checkout = world.repo.parent / "owner-checkout"
    _git(world.repo, "worktree", "add", "-q", str(checkout), BRANCH)
    handoff_id = world.hand_off(FEATURE)

    assert world.ref() == world.base == world.head()
    assert _git(checkout, "status", "--porcelain").strip() == ""  # the checkout shows nothing reversed
    (action,) = world.integrate_actions()
    result = runs.action_result(action)
    assert (action["status"], result["status"]) == ("accepted", ri.BRANCH_CHECKED_OUT)
    assert merges == []  # refused before any build
    (question,) = _held_questions(world)
    assert str(checkout) in question["body"] and "integration branch integration is checked out" in question["body"]
    assert world.row(handoff_id)["status"] == handoff.ACCEPTED and world.task().status == "review"
    assert world.events("integration_refused")[0]["ref"] == REF

    world.drive(2)  # held: nothing more is tried while the question is pending
    assert len(world.integrate_actions()) == 1

    _free_and_answer(world, checkout)
    world.drive(3)
    assert world.row(handoff_id)["status"] == handoff.INTEGRATED
    assert world.ref() == world.head() == world.row(handoff_id)["candidate_commit"]


def test_a_branch_checked_out_during_the_build_is_refused_before_the_swap(world, monkeypatch):
    checkout = world.repo.parent / "late-checkout"
    real = ri._combine

    def combine_then_check_out(*args, **kwargs):
        combined = real(*args, **kwargs)
        _git(world.repo, "worktree", "add", "-q", str(checkout), BRANCH)
        return combined
    monkeypatch.setattr(ri, "_combine", combine_then_check_out)
    handoff_id = world.hand_off(FEATURE)

    assert world.ref() == world.base == world.head()
    (action,) = world.integrate_actions()
    assert runs.action_result(action)["status"] == ri.BRANCH_CHECKED_OUT
    assert str(checkout) in _held_questions(world)[0]["body"]
    assert world.row(handoff_id)["status"] == handoff.ACCEPTED


def test_a_run_naming_no_integration_branch_never_integrates_onto_the_fork_branch(world):
    with kb.write_txn(world.conn):
        world.conn.execute("UPDATE epic_runs SET terms = ? WHERE id = ?", (json.dumps(
            {"repo": {"path": str(world.repo), "fork_branch": BRANCH}}), world.run_id))
    handoff_id = world.hand_off(FEATURE)

    assert world.integrate_actions() == [] and world.ref() == world.base
    assert any("name no integration branch" in q["body"] for q in runs.list_questions(world.conn, world.run_id))
    assert world.row(handoff_id)["status"] == handoff.ACCEPTED


def test_settled_proposal_refs_are_pruned_and_recovery_by_sha_survives_a_restart(world, merges, monkeypatch):
    # Round 1 builds and proposes, then is refused before the swap: settled, nothing moved.
    checkout = world.repo.parent / "late-checkout"
    real = ri._combine

    def combine_then_check_out(*args, **kwargs):
        combined = real(*args, **kwargs)
        if not checkout.exists():
            _git(world.repo, "worktree", "add", "-q", str(checkout), BRANCH)
        return combined
    monkeypatch.setattr(ri, "_combine", combine_then_check_out)
    handoff_id = world.hand_off(FEATURE)
    (first,) = world.integrate_actions()
    assert runs.action_result(first)["status"] == ri.BRANCH_CHECKED_OUT
    assert _proposals(world) == {first["id"]}

    # Round 2 lists round 1 as settled, prunes it, swaps, and the gateway dies before recording.
    monkeypatch.setattr(ri, "_combine", real)
    _free_and_answer(world, checkout)
    runs.run_step(world.conn)
    second = world.integrate_actions()[-1]
    assert runs.action_inputs(second)["prune_proposals"] == [first["id"]]
    claimed, result = _crash_mid_integrate(world, run_it=True)
    assert claimed["id"] == second["id"] and result["pruned"] == [ri.proposal_ref(world.run_id, first["id"])]
    assert _proposals(world) == {second["id"]}
    assert world.ref() == result["new_sha"] != world.head()  # moved, not recorded

    # The restart: the unsettled round's own proposal ref was never listed, so recovery reads it.
    assert second["id"] not in ri._prunable(world.conn, runs.get_run(world.conn, world.run_id))
    step = runs.run_step(world.conn, startup=True)
    assert second["id"] in step.unknown
    world.drive(2)
    second = world.integrate_actions()[-1]
    observed = runs.action_result(second)["observation"]
    assert (second["outcome"], observed["recovered"], observed["new_sha"]) == ("succeeded", True, result["new_sha"])
    assert world.row(handoff_id)["status"] == handoff.INTEGRATED and world.head() == result["new_sha"]

    # The accepted one is kept until the run ends; then every proposal ref goes.
    run = runs.get_run(world.conn, world.run_id)
    assert ri._prunable(world.conn, run) == [first["id"]] and _proposals(world) == {second["id"]}
    git_dir = str(world.repo / ".git")
    assert ri.branches.prune_proposal_refs(git_dir, world.run_id) == [ri.proposal_ref(world.run_id, second["id"])]
    assert _proposals(world) == set() and world.ref() == result["new_sha"]
    assert len(merges) == 2  # round 1 and round 2; the recovery merged nothing
