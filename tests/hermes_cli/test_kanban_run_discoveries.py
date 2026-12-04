"""Discovery rules inside the confirmed scope (hermes-agent-dkt.19, task 3.4).

Spec: beads-epic-runner design Decision 12; requirement "Discoveries stay within the confirmed
scope", scenarios "A regression under an existing criterion", "A new obligation" and "The process
dies after filing".

Acceptance here: after a kill right after filing, the next tick files nothing new; a regression
under an existing criterion creates no new budget; a new obligation produces a question.

Every Beads repository is a disposable one under pytest's tmp dir (the claims tests' sandbox).
No real board is read or written.
"""

from __future__ import annotations

import json

import pytest

from gateway import epic_run_discoveries as gw_disc
from gateway.epic_run_executor import ActionKindRegistry, EpicRunExecutor, ExecutorAction, ObserverRegistry
from hermes_cli import beads_discoveries as bdisc
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_epic_runs as runs
from hermes_cli import kanban_run_cards as rc
from hermes_cli import kanban_run_discoveries as disc
from hermes_cli import kanban_run_handoff as handoff
from tests.hermes_cli.test_epic_run_beads_claims import BD, Recorder, Sandbox

pytestmark = pytest.mark.skipif(BD is None, reason="bd is not installed")
ACTOR = "epic-runner-actor"


@pytest.fixture(scope="module")
def sandbox(tmp_path_factory):
    return Sandbox(tmp_path_factory.mktemp("beads-discoveries"))


@pytest.fixture
def board(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    for var in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_DB", "HERMES_KANBAN_RUN_ID", "HERMES_KANBAN_BOARD"):
        monkeypatch.delenv(var, raising=False)
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    # Beads health is bead 2.3's concern: count every run's Beads as healthy here.
    monkeypatch.setattr(disc, "_beads_ready", lambda conn, run_id: True)
    saved_phases, saved_rules = dict(runs._PHASES), dict(runs._ACTION_RULES)
    runs._PHASES.clear()
    disc.install()
    conn = kbc.connect()
    try:
        yield conn
    finally:
        conn.close()
        runs._PHASES.clear()
        runs._PHASES.update(saved_phases)
        runs._ACTION_RULES.clear()
        runs._ACTION_RULES.update(saved_rules)


def _executor(sandbox, runner=None):
    registry, observers = ActionKindRegistry(), ObserverRegistry()
    gw_disc.install(registry=registry, observers=observers, bd=BD, env=sandbox.env, runner=runner)
    return EpicRunExecutor(lambda: ["default"], registry=registry, observers=observers,
                           connect=lambda _board: kbc.connect())


def _execute(executor):
    executor.poll_once()
    assert executor.wait_idle(timeout=120)


class Run:
    """An epic with two required issues, each with one confirmed criterion, and their run cards."""

    def __init__(self, conn, sandbox):
        self.conn, self.sandbox = conn, sandbox
        self.epic = sandbox.bd("create", "Epic", "--type", "epic", "--silent").stdout.strip().splitlines()[-1]
        self.a = self._child("Login")
        self.b = self._child("Logout")
        self.terms = {"beads": {"actor": ACTOR}, "required": [
            {"issue_id": self.a, "title": "Login", "criteria": [
                {"id": f"{self.a}#c1", "text": "Login works with a password", "probe": None}]},
            {"issue_id": self.b, "title": "Logout", "criteria": [
                {"id": f"{self.b}#c1", "text": "Logout clears the session", "probe": None}]}]}
        self.run_id = runs.create_run(conn, epic_id=self.epic, repo=str(sandbox.repo), terms=self.terms)
        with kb.write_txn(conn):
            for issue in (self.a, self.b):
                conn.execute("INSERT INTO epic_run_requirements (run_id, issue_id, title, created_at, updated_at) "
                             "VALUES (?, ?, ?, 1, 1)", (self.run_id, issue, issue))
        self.card_a = rc.create_run_card(conn, run_id=self.run_id, issue_id=self.a, title=self.a, assignee="w")
        self.card_b = rc.create_run_card(conn, run_id=self.run_id, issue_id=self.b, title=self.b, assignee="w")

    def _child(self, title):
        return self.sandbox.bd("create", title, "--parent", self.epic, "--silent").stdout.strip().splitlines()[-1]

    def handoff(self, task_id, discoveries, *, status="stamped", hid=None):
        """A handoff the runner has stamped, with the worker's discoveries."""
        hid = hid or f"rh_{task_id[-6:]}{len(self.handoffs())}"
        items = handoff._normalize_discoveries(hid, discoveries)
        with kb.write_txn(self.conn):
            self.conn.execute(
                "INSERT INTO epic_run_handoffs (handoff_id, run_id, task_id, attempt_run_id, claim_lock, status, "
                "summary, discoveries, requested_at) VALUES (?, ?, ?, ?, 'lock', ?, 'done', ?, 1)",
                (hid, self.run_id, task_id, len(self.handoffs()) + 1, status, json.dumps(items)))
        return hid

    def handoffs(self):
        return self.conn.execute("SELECT handoff_id FROM epic_run_handoffs").fetchall()

    def show(self, issue_id):
        return json.loads(self.sandbox.bd("show", issue_id, "--json").stdout)[0]

    def filed(self, did):
        """Every Beads issue carrying ``did``'s reference."""
        out = self.sandbox.bd("list", "--all", "--label", bdisc.DISCOVERY_LABEL, "--limit", "0", "--json").stdout
        return [i for i in (json.loads(out) if out.strip() else []) if i.get("external_ref") == bdisc.external_ref(did)]

    def budget_state(self):
        """Everything a new budget would show up in: required issues, cards, terms and charges."""
        return {
            "requirements": [tuple(r) for r in self.conn.execute(
                "SELECT issue_id, task_id, status FROM epic_run_requirements WHERE run_id = ? ORDER BY id",
                (self.run_id,))],
            "tasks": [r[0] for r in self.conn.execute("SELECT id FROM tasks ORDER BY id")],
            "terms": runs.get_run(self.conn, self.run_id)["terms"],
            "charges": [tuple(r) for r in self.conn.execute(
                "SELECT id, consecutive_failures, max_retries FROM tasks ORDER BY id")],
            "history": {t: handoff.budget_history(self.conn, t) for t in (self.card_a, self.card_b)},
        }

    def file_keys(self):
        return [a["action_key"] for a in runs.list_actions(self.conn, self.run_id) if a["kind"] == "file"]


# --------------------------------------------------------------------------
# Classification
# --------------------------------------------------------------------------

CRITERIA = [{"id": "ep-1#c1", "issue_id": "ep-1", "text": "Login works"},
            {"id": "ep-2#c1", "issue_id": "ep-2", "text": "Logout works"}]


@pytest.mark.parametrize("item, expected", [
    ({"criterion": "ep-2#c1"}, {"kind": "criterion", "criterion_id": "ep-2#c1", "criterion_issue": "ep-2"}),
    ({"criterion": "#c1"}, {"kind": "criterion", "criterion_id": "ep-1#c1", "criterion_issue": "ep-1"}),
    ({"criterion": "login WORKS"}, {"kind": "criterion", "criterion_id": "ep-1#c1", "criterion_issue": "ep-1"}),
    ({"criterion": "ep-1#c9"}, {"kind": "obligation", "criterion_id": "ep-1#c9"}),
    ({"required": True}, {"kind": "obligation"}),
    ({"required": True, "issue": "ep-7"}, {"kind": "obligation"}),
    ({"issue": "ep-7"}, {"kind": "existing", "matched_issue": "ep-7"}),
    ({}, {"kind": "follow_up"}),
])
def test_classify(item, expected):
    assert disc.classify({"text": "x", **item}, issue_id="ep-1", criteria=CRITERIA) == expected


def test_handoff_items_keep_what_the_worker_named():
    items = handoff._normalize_discoveries("rh_1", [
        "plain", {"text": "regressed", "criterion": "ep-1#c1", "scope": "src/a.py"},
        {"text": "needs rate limit", "required": True}, {"text": "dup", "issue": "ep-9", "required": "yes"}])
    assert items == [
        {"item_id": "rh_1.d1", "text": "plain"},
        {"item_id": "rh_1.d2", "text": "regressed", "criterion": "ep-1#c1", "scope": ["src/a.py"]},
        {"item_id": "rh_1.d3", "text": "needs rate limit", "required": True},
        {"item_id": "rh_1.d4", "text": "dup", "issue": "ep-9"}]


# --------------------------------------------------------------------------
# A regression under an existing criterion
# --------------------------------------------------------------------------

def test_a_regression_under_an_existing_criterion_creates_no_new_budget(board, sandbox):
    run = Run(board, sandbox)
    # The worker on Logout finds Login's confirmed criterion failing again.
    hid = run.handoff(run.card_b, [{"text": "Password login fails after the session change",
                                    "criterion": f"{run.a}#c1"}])
    before = run.budget_state()
    did = disc.discovery_id(hid, f"{hid}.d1")
    executor = _executor(sandbox)
    try:
        runs.run_step(board)  # recorded, and the filing reserved, before anything is filed
        row = disc.get_discovery(board, did)
        assert (row["kind"], row["status"], row["criterion_id"], row["criterion_issue"]) == (
            "criterion", "recorded", f"{run.a}#c1", run.a)
        assert run.file_keys() == [disc.file_key(did, 1)] and run.filed(did) == []
        _execute(executor)
        runs.run_step(board)
    finally:
        executor.shutdown(wait=True)

    row = disc.get_discovery(board, did)
    assert row["status"] == "filed"
    [child] = run.filed(did)
    assert child["id"] == row["beads_id"]
    # A Beads child under the criterion's issue, and the discovering issue depends on it.
    assert run.show(child["id"]).get("parent") == run.a
    deps = {d["id"]: d.get("dependency_type") for d in run.show(run.b).get("dependencies") or []}
    assert deps.get(child["id"]) == "blocks"
    # No new budget: no required issue, card, term or charge appeared.
    assert run.budget_state() == before
    assert runs.list_questions(board, run.run_id) == []


# --------------------------------------------------------------------------
# A new obligation
# --------------------------------------------------------------------------

def test_a_new_obligation_produces_a_question(board, sandbox):
    run = Run(board, sandbox)
    hid = run.handoff(run.card_a, [
        {"text": "Login needs rate limiting to be safe", "required": True},
        {"text": "Lockout after five tries", "criterion": "Accounts lock after five failed logins"}])
    before = run.budget_state()
    executor = _executor(sandbox)
    try:
        for _ in range(2):  # a second pass asks nothing new
            runs.run_step(board)
            _execute(executor)
        runs.run_step(board)
    finally:
        executor.shutdown(wait=True)

    questions = runs.list_questions(board, run.run_id)
    assert [(q["question_key"], q["kind"], q["status"]) for q in questions] == [
        (f"discovery:{hid}:{hid}.d1", "new_obligation", "pending"),
        (f"discovery:{hid}:{hid}.d2", "new_obligation", "pending")]
    assert "rate limiting" in questions[0]["body"] and "required set" in questions[0]["body"]
    assert "not a confirmed criterion" in questions[1]["body"]
    for n, q in enumerate(questions, 1):
        row = disc.get_discovery(board, disc.discovery_id(hid, f"{hid}.d{n}"))
        assert (row["kind"], row["status"], row["question_id"]) == ("obligation", "asked", q["id"])
    # Not added to scope: the required set, terms and cards are unchanged, and nothing is filed.
    assert run.budget_state() == before
    assert run.file_keys() == []
    assert run.filed(disc.discovery_id(hid, f"{hid}.d1")) == []


# --------------------------------------------------------------------------
# Follow-ups, and a kill right after filing
# --------------------------------------------------------------------------

def test_a_kill_right_after_filing_files_nothing_new_on_the_next_tick(board, sandbox):
    run = Run(board, sandbox)
    hid = run.handoff(run.card_a, ["The README still names the old login flag"])
    did = disc.discovery_id(hid, f"{hid}.d1")
    runs.run_step(board)
    # A previous process claimed the filing, filed it in Beads, and died before recording it.
    [row] = runs.claim_actions(board, executor_id="exec-dead", kinds=["file"])
    action = ExecutorAction(id=row["id"], board="default", run_id=run.run_id, kind="file",
                            key=row["action_key"], expected_head=None, inputs=runs.action_inputs(row), attempt=1)
    first = gw_disc.make_handler(bd=BD, env=sandbox.env)(action)
    assert first.outcome == "succeeded" and len(run.filed(did)) == 1

    rec = Recorder()
    executor = _executor(sandbox, runner=rec)
    try:
        step = runs.run_step(board, startup=True)  # the restart: the filing is held unknown
        assert row["id"] in step.unknown
        _execute(executor)  # the settle observation finds the issue by its discovery ID
        runs.run_step(board)
        _execute(executor)
        runs.run_step(board)
    finally:
        executor.shutdown(wait=True)

    assert not any("create" in argv for argv in rec.calls)
    assert any("list" in argv and bdisc.DISCOVERY_LABEL in argv for argv in rec.calls)
    [issue] = run.filed(did)
    found = disc.get_discovery(board, did)
    assert (found["status"], found["beads_id"]) == ("filed", issue["id"])
    assert run.file_keys() == [disc.file_key(did, 1)]  # nothing reserved to file it again
    # A follow-up: filed under the epic, and it blocks nothing.
    assert run.show(issue["id"]).get("parent") == run.epic
    for required in (run.a, run.b):
        assert issue["id"] not in {d["id"] for d in run.show(required).get("dependencies") or []}


def test_a_failed_round_finds_the_issue_already_filed_instead_of_filing_again(board, sandbox, monkeypatch):
    run = Run(board, sandbox)
    hid = run.handoff(run.card_b, [{"text": "Logout leaves a cookie", "criterion": "#c1"}])
    did = disc.discovery_id(hid, f"{hid}.d1")
    # bd files the child but the dependency fails: the round fails with the issue named.
    rec = Recorder()

    def flaky(argv, **kwargs):
        if "dep" in argv:
            return __import__("subprocess").CompletedProcess(argv, 1, "", "Error: database is locked")
        return rec(argv, **kwargs)

    executor = _executor(sandbox, runner=flaky)
    try:
        runs.run_step(board)
        _execute(executor)
        runs.run_step(board)
    finally:
        executor.shutdown(wait=True)
    assert disc.get_discovery(board, did)["status"] == "recorded" and len(run.filed(did)) == 1

    later = runs._now() + disc.FILE_RETRY_SECONDS + 1
    monkeypatch.setattr(runs, "_now", lambda: later)
    rec = Recorder()
    executor = _executor(sandbox, runner=rec)
    try:
        runs.run_step(board)
        _execute(executor)
        runs.run_step(board)
    finally:
        executor.shutdown(wait=True)
    [child] = run.filed(did)
    assert disc.get_discovery(board, did)["status"] == "filed"
    assert not any("create" in argv for argv in rec.calls)
    assert run.file_keys() == [disc.file_key(did, 1), disc.file_key(did, 2)]
    assert child["id"] in {d["id"] for d in run.show(run.b).get("dependencies") or []}


def test_existing_issue_matches_are_recorded_and_closeout_sees_what_is_unsettled(board, sandbox):
    run = Run(board, sandbox)
    hid = run.handoff(run.card_a, [{"text": "same as Logout's bug", "issue": run.b}, "Follow up on docs"])
    assert disc.unsettled_discoveries(board, hid) == [f"{hid}.d1", f"{hid}.d2"]
    runs.run_step(board)
    matched = disc.get_discovery(board, disc.discovery_id(hid, f"{hid}.d1"))
    assert (matched["kind"], matched["status"], matched["matched_issue"]) == ("existing", "matched", run.b)
    assert run.file_keys() == [disc.file_key(disc.discovery_id(hid, f"{hid}.d2"), 1)]
    assert disc.unsettled_discoveries(board, hid) == [f"{hid}.d2"]


def test_a_handoff_not_yet_stamped_or_superseded_is_not_processed(board, sandbox):
    run = Run(board, sandbox)
    run.handoff(run.card_a, ["requested only"], status="requested")
    run.handoff(run.card_b, ["superseded"], status="superseded")
    runs.run_step(board)
    assert disc.list_discoveries(board, run.run_id) == [] and run.file_keys() == []
