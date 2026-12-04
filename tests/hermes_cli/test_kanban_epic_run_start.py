"""Chat start: the proposal with probes, the bound confirmation, one run per epic (hermes-agent-dkt.12).

Spec: beads-epic-runner, design Decisions 2, 4, 14 and 15 (kickoff); requirements "A person
starts each run with one bound confirmation" and "One unfinished run per epic".
"""

from __future__ import annotations

import copy
import json
import sqlite3
import subprocess
from pathlib import Path

import os
import tempfile
import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_epic_run_beads_health as beads_health
from hermes_cli import kanban_epic_routes as registry
from hermes_cli import kanban_epic_run_start as start
from hermes_cli import kanban_epic_runs as runs
from hermes_cli import kanban_epic_snapshot as snapshot
from hermes_cli import kanban_run_admission as adm

EPIC = "bd-epic"
# The origin home is a Hermes profile home path (record_chat_origin); use an already-resolved one,
# since run cards link to the resolved home the chat's Threads list compares (hermes-agent-dkt.26).
ORIGIN = {"session_id": "sess-1", "home": os.path.realpath(tempfile.gettempdir())}
ROUTE = {"provider": "openai-codex", "model": "gpt-5.5"}
CLAUDE = {"provider": "claude-subscription", "model": "claude-opus"}


def _offered(*routes):
    """A route registry where exactly ``routes`` are approved, in the plan and qualified."""
    models: dict = {}
    for r in routes:
        models.setdefault(r["provider"], []).append(r["model"])
    specs = tuple(registry.RouteSpec(name=p, provider=p, lane="host-tools", adapter="a", approved=True,
                                     endpoint=f"process://{p}", credential_sources=("process",),
                                     plan_models=tuple(m)) for p, m in sorted(models.items()))
    quals = {(r["provider"], r["model"], "host-tools"): {"result": "passed", "adapter": "a"} for r in routes}
    return registry.RouteCatalog(specs, {}, quals)


@pytest.fixture
def kanban_home(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for var in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_DB", "HERMES_KANBAN_RUN_ID", "HERMES_KANBAN_BOARD"):
        monkeypatch.delenv(var, raising=False)
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    return home


@pytest.fixture
def conn(kanban_home):
    c = kbc.connect()
    try:
        yield c
    finally:
        c.close()


def _issue(iid, *, deps=(), priority=2, criteria="- it works", description="", **extra):
    return {"id": iid, "title": f"title {iid}", "status": "open", "priority": priority,
            "issue_type": "task", "description": description, "acceptance_criteria": criteria,
            "dependencies": [{"issue_id": iid, "depends_on_id": EPIC, "type": "parent-child"}]
            + [{"issue_id": iid, "depends_on_id": d, "type": "blocks"} for d in deps], **extra}


def _git(cwd, *args):
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True).stdout


def git_repo(path, branch="epic/branch") -> str:
    """Make ``path`` a disposable repository (checked out on ``main``) with the fork ``branch``;
    return the branch's head. Confirmation creates the run's integration branch here."""
    path = Path(path)
    if not (path / ".git").exists():
        _git(path.parent, "init", "-q", "-b", "main", str(path))
        _git(path, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
             "commit", "-q", "--allow-empty", "-m", "base")
    if _git(path, "branch", "--list", branch).strip() == "":
        _git(path, "branch", branch)
    return _git(path, "rev-parse", f"refs/heads/{branch}").strip()


def advance(path, branch="epic/branch") -> str:
    """A new commit on ``branch`` (not checked out anywhere); return it."""
    tree = _git(path, "rev-parse", f"{branch}^{{tree}}").strip()
    sha = _git(path, "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
               "commit-tree", tree, "-p", branch, "-m", "moved").strip()
    _git(path, "update-ref", f"refs/heads/{branch}", sha)
    return sha


class FakeReader:
    """Beads as a dict: what the real RepoReader would read. The branch head is read from the
    disposable repository :func:`_kwargs` makes, unless a test sets ``head_sha``."""

    def __init__(self, issues, *, head=None, outside=None, epic=None):
        self.issues = {i["id"]: i for i in issues}
        self.epic_issue = {"title": "The epic", "issue_type": "epic", **(epic or {})}
        self.head_sha = head
        self.outside = dict(outside or {})

    def epic(self, epic_id):
        return {"id": epic_id, **copy.deepcopy(self.epic_issue)}

    def open_children(self, epic_id):
        return [copy.deepcopy(i) for i in self.issues.values()]

    def statuses(self, ids):
        return {i: self.outside.get(i, "unknown") for i in ids}

    def head(self, branch):
        return self.head_sha

    def identity(self):
        return "https://example.invalid/owner/repo.git"


def _probe(where="checkout", expected="exit 0"):
    return {"check": "the focused tests pass", "expected": expected, "where": where,
            "command": "scripts/run_tests.sh tests/x"}


def _kwargs(tmp_path, reader, **over):
    change = tmp_path / "change"
    if not change.exists():
        (change / "specs").mkdir(parents=True)
        (change / "design.md").write_text("# Design\n")
    head = git_repo(tmp_path)
    if reader.head_sha is None:
        reader.head_sha = head
    kw = dict(epic_id=EPIC, repo_path=str(tmp_path), fork_branch="epic/branch", staging_target="practice",
              deploy_grant=False, default_route=ROUTE, change_dir=str(change), width_limit=4,
              kanban_config={}, reader=reader, route_catalog=_offered(ROUTE, CLAUDE),
              criteria={iid: [{"criterion": "it works", "probe": _probe()}] for iid in reader.issues},
              scopes={iid: [f"src/{iid}"] for iid in reader.issues})
    kw.update(over)
    return kw


def _board_root():
    return str(snapshot.board_root_for_db(kb.kanban_db_path()))


def _confirm(conn, kw, proposal=None):
    proposal = proposal or start.build_proposal(**kw)
    return start.confirm_start(conn, confirmed_digest=proposal["digest"], origin=ORIGIN,
                               board_root=_board_root(), **kw)


def _count(conn, table):
    return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


# --- Acceptance: changing a material term forces a new confirmation ------------------------

def _change_probe(kw, reader):
    kw["criteria"]["bd-1"] = [{"criterion": "it works", "probe": _probe(expected="exit 1")}]


def _change_scope(kw, reader):
    kw["scopes"]["bd-1"] = ["src/elsewhere"]


def _change_route(kw, reader):
    kw["route_overrides"] = {"bd-1": dict(CLAUDE)}


def _change_grant(kw, reader):
    kw["deploy_grant"] = True


def _change_width(kw, reader):
    kw["width_limit"] = 1


def _new_issue_in_beads(kw, reader):
    reader.issues["bd-3"] = _issue("bd-3", description="Scope: src/bd-3")
    kw["criteria"]["bd-3"] = [{"criterion": "it works", "probe": _probe()}]


def _issue_retitled_in_beads(kw, reader):
    reader.issues["bd-2"]["title"] = "a different job"


def _dependency_added_in_beads(kw, reader):
    reader.issues["bd-2"]["dependencies"].append({"issue_id": "bd-2", "depends_on_id": "bd-1", "type": "blocks"})


def _branch_moved(kw, reader):
    reader.head_sha = advance(kw["repo_path"])


def _description_changed_in_beads(kw, reader):
    reader.issues["bd-1"]["description"] = "Run the barrier step before handing off."


def _design_added_in_beads(kw, reader):
    reader.issues["bd-1"]["design"] = "Use a lock file."


def _notes_added_in_beads(kw, reader):
    reader.issues["bd-2"]["notes"] = "The old helper is deprecated."


def _epic_description_changed_in_beads(kw, reader):
    reader.epic_issue["description"] = "Ship the whole flow behind one flag."


def _epic_design_added_in_beads(kw, reader):
    reader.epic_issue["design"] = "One table per run."


@pytest.mark.parametrize("change", [
    _change_probe, _change_scope, _change_route, _change_grant, _change_width,
    _new_issue_in_beads, _issue_retitled_in_beads, _dependency_added_in_beads, _branch_moved,
    _description_changed_in_beads, _design_added_in_beads, _notes_added_in_beads,
    _epic_description_changed_in_beads, _epic_design_added_in_beads,
])
def test_changing_a_material_term_forces_a_new_confirmation(conn, tmp_path, change):
    reader = FakeReader([_issue("bd-1"), _issue("bd-2")])
    kw = _kwargs(tmp_path, reader)
    seen = start.build_proposal(**kw)

    change(kw, reader)
    with pytest.raises(start.StartRefused) as refused:
        start.confirm_start(conn, confirmed_digest=seen["digest"], origin=ORIGIN,
                            board_root=_board_root(), **kw)

    assert refused.value.reason == "proposal_changed"
    assert refused.value.proposal["digest"] != seen["digest"]
    assert _count(conn, "epic_runs") == 0 and _count(conn, "epic_run_requirements") == 0
    # Asking again: confirming the new proposal starts the run.
    run_id = start.confirm_start(conn, confirmed_digest=refused.value.proposal["digest"],
                                 origin=ORIGIN, board_root=_board_root(), **kw)
    assert runs.get_run(conn, run_id)["epic_id"] == EPIC


def test_a_confirmation_of_an_edited_proposal_is_refused(conn, tmp_path):
    reader = FakeReader([_issue("bd-1")])
    proposal = start.build_proposal(**_kwargs(tmp_path, reader))
    edited = copy.deepcopy(proposal)
    edited["deploy_grant"] = True  # edited after the person saw it; the stored digest is stale

    for p, digest in ((edited, proposal["digest"]), (edited, start.proposal_digest(edited))):
        with pytest.raises(start.StartRefused) as refused:
            start.confirm_proposal(conn, p, confirmed_digest=digest, origin=ORIGIN, board_root=_board_root())
        assert refused.value.reason == "proposal_changed"
    assert _count(conn, "epic_runs") == 0


def test_an_unchanged_proposal_confirms(conn, tmp_path):
    reader = FakeReader([_issue("bd-1")])
    kw = _kwargs(tmp_path, reader)
    assert start.build_proposal(**kw)["digest"] == start.build_proposal(**kw)["digest"]
    run_id = _confirm(conn, kw)
    assert runs.get_run(conn, run_id)["status"] == "active"


# --- The Beads issue text is frozen and digest-covered (hermes-agent-dkt.62) ---------------

def _finish(conn, run_id):
    with kb.write_txn(conn):
        conn.execute("UPDATE epic_runs SET status = 'delivered', ended_at = 1 WHERE id = ?", (run_id,))


def test_the_snapshot_freezes_each_issues_description_design_and_notes(conn, tmp_path):
    reader = FakeReader([_issue("bd-1", description="Do the steps.\n\nScope: src/bd-1",
                                design="One module.", notes="Ask nobody."), _issue("bd-2")])
    kw = _kwargs(tmp_path, reader)
    proposal = start.build_proposal(**kw)
    assert proposal["required"][0]["description"] == "Do the steps.\n\nScope: src/bd-1"
    run_id = _confirm(conn, kw, proposal)

    snap = snapshot.get_snapshot(conn, run_id)
    frozen = {r["issue_id"]: r for r in json.loads((snap.path / "required-set.json").read_text())}
    assert (frozen["bd-1"]["description"], frozen["bd-1"]["design"], frozen["bd-1"]["notes"]) == (
        "Do the steps.\n\nScope: src/bd-1", "One module.", "Ask nobody.")
    assert (frozen["bd-2"]["description"], frozen["bd-2"]["design"], frozen["bd-2"]["notes"]) == ("", "", "")
    terms = json.loads(runs.get_run(conn, run_id)["terms"])
    assert terms["required"][0]["description"] == "Do the steps.\n\nScope: src/bd-1"


def test_the_snapshot_digest_changes_when_only_a_description_changes(conn, tmp_path):
    reader = FakeReader([_issue("bd-1", description="first wording")])
    kw = _kwargs(tmp_path, reader)
    first = _confirm(conn, kw)
    _finish(conn, first)
    reader.issues["bd-1"]["description"] = "second wording"
    second = _confirm(conn, kw)
    _finish(conn, second)
    again = _confirm(conn, kw)  # the same inputs again: the same digest

    digests = [snapshot.get_snapshot(conn, r).digest for r in (first, second, again)]
    assert digests[0] != digests[1] and digests[1] == digests[2]


# --- The epic's own text is frozen and digest-covered (hermes-agent-dkt.65) ----------------

def test_the_epic_text_is_a_term_and_frozen_in_the_snapshot(conn, tmp_path):
    reader = FakeReader([_issue("bd-1")], epic={"description": "Why the epic exists.", "notes": "Ask Ryder."})
    kw = _kwargs(tmp_path, reader)
    proposal = start.build_proposal(**kw)
    assert proposal["epic_text"] == {"description": "Why the epic exists.", "design": "", "notes": "Ask Ryder."}
    run_id = _confirm(conn, kw, proposal)

    terms = json.loads(runs.get_run(conn, run_id)["terms"])
    assert terms["epic_text"] == proposal["epic_text"]
    snap = snapshot.get_snapshot(conn, run_id)
    assert json.loads((snap.path / "epic.json").read_text()) == {
        "epic_id": EPIC, "title": "The epic", "description": "Why the epic exists.", "design": "",
        "notes": "Ask Ryder."}
    manifest = json.loads((snap.path / snapshot.MANIFEST_NAME).read_text())
    assert "epic.json" in json.dumps(manifest["files"])
    assert snapshot.verify_snapshot(snap)


def test_changing_only_the_epic_description_changes_both_digests(conn, tmp_path):
    reader = FakeReader([_issue("bd-1")], epic={"description": "first wording"})
    kw = _kwargs(tmp_path, reader)
    seen = start.build_proposal(**kw)
    first = _confirm(conn, kw, seen)
    _finish(conn, first)
    reader.epic_issue["description"] = "second wording"
    with pytest.raises(start.StartRefused) as refused:
        start.confirm_start(conn, confirmed_digest=seen["digest"], origin=ORIGIN, board_root=_board_root(), **kw)
    assert refused.value.reason == "proposal_changed"
    second = _confirm(conn, kw)

    assert refused.value.proposal["digest"] != seen["digest"]
    assert snapshot.get_snapshot(conn, first).digest != snapshot.get_snapshot(conn, second).digest


def test_a_proposal_from_before_the_epic_text_freezes_without_epic_json(conn, tmp_path):
    """A proposal built before hermes-agent-dkt.65 has no ``epic_text``: it still confirms, and its
    snapshot simply has no epic.json."""
    reader = FakeReader([_issue("bd-1")])
    proposal = start.build_proposal(**_kwargs(tmp_path, reader))
    old = {k: v for k, v in proposal.items() if k not in ("epic_text", "digest")}
    old["digest"] = start.proposal_digest(old)
    run_id = start.confirm_proposal(conn, old, confirmed_digest=old["digest"], origin=ORIGIN,
                                    board_root=_board_root())
    snap = snapshot.get_snapshot(conn, run_id)
    assert not (snap.path / "epic.json").exists() and snapshot.verify_snapshot(snap)
    assert "epic_text" not in json.loads(runs.get_run(conn, run_id)["terms"])


def test_the_proposal_shows_the_size_of_each_issues_text_and_the_epics(tmp_path):
    from hermes_cli import kanban_epic_run_entry as entry
    reader = FakeReader([_issue("bd-1", description="x" * 1234, notes="y"), _issue("bd-2")],
                        epic={"description": "e" * 2345})
    text = entry.format_proposal(start.build_proposal(**_kwargs(tmp_path, reader)))
    assert "Epic text every worker is given: description 2,345 characters; no design; no notes." in text
    lines = text.splitlines()
    one, two = lines.index(next(l for l in lines if l.startswith("  bd-1:"))), \
        lines.index(next(l for l in lines if l.startswith("  bd-2:")))
    assert lines[one + 1] == "    Beads text: description 1,234 characters; no design; notes 1 character"
    assert lines[two + 1] == "    Beads text: no description; no design; no notes"
    # A pending proposal saved before these were terms still shows.
    old = start.build_proposal(**_kwargs(tmp_path, reader))
    old.pop("epic_text")
    for req in old["required"]:
        for field in start.ISSUE_TEXT_FIELDS:
            req.pop(field)
    old_text = entry.format_proposal(old)
    assert "Epic text every worker is given: no description; no design; no notes." in old_text


def test_a_changed_epic_description_is_named_in_the_refusal():
    from hermes_cli import kanban_epic_run_entry as entry
    assert entry.changed_terms({"epic_text": {"description": "a"}, "digest": "1"},
                               {"epic_text": {"description": "b"}, "digest": "2"}) == [
        "the epic's description, design or notes"]


# --- Acceptance: a request while a run is incomplete points to it --------------------------

@pytest.mark.parametrize("status", ["active", "paused", "incomplete"])
def test_a_request_while_a_run_is_unfinished_points_to_it(conn, tmp_path, status):
    reader = FakeReader([_issue("bd-1")])
    kw = _kwargs(tmp_path, reader)
    run_id = _confirm(conn, kw)
    if status != "active":
        runs.set_run_status(conn, run_id, status)

    with pytest.raises(start.StartRefused) as asked:
        start.propose_run(conn, **kw)
    assert asked.value.reason == "run_unfinished"
    assert asked.value.run_id == run_id and asked.value.run_status == status
    assert run_id in str(asked.value)

    fresh = start.build_proposal(**kw)
    with pytest.raises(start.StartRefused) as again:
        start.confirm_proposal(conn, fresh, confirmed_digest=fresh["digest"], origin=ORIGIN,
                               board_root=_board_root())
    assert again.value.reason == "run_unfinished" and again.value.run_id == run_id
    assert [r["id"] for r in conn.execute("SELECT id FROM epic_runs")] == [run_id]


def test_a_finished_run_lets_the_epic_start_again(conn, tmp_path):
    reader = FakeReader([_issue("bd-1")])
    kw = _kwargs(tmp_path, reader)
    first = _confirm(conn, kw)
    with kb.write_txn(conn):
        conn.execute("UPDATE epic_runs SET status = 'delivered', ended_at = 1 WHERE id = ?", (first,))
    second = _confirm(conn, kw)
    assert second != first


def test_the_board_holds_at_most_one_unfinished_run_per_epic(conn):
    names = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'")]
    assert "idx_epic_runs_one_unfinished" in names
    runs.create_run(conn, epic_id=EPIC)
    with pytest.raises(sqlite3.IntegrityError):
        runs.create_run(conn, epic_id=EPIC)
    runs.create_run(conn, epic_id="another-epic")


def test_a_race_past_the_check_still_points_to_the_run(conn, tmp_path, monkeypatch):
    reader = FakeReader([_issue("bd-1")])
    kw = _kwargs(tmp_path, reader)
    proposal = start.build_proposal(**kw)
    other = runs.create_run(conn, epic_id=EPIC)
    monkeypatch.setattr(start, "unfinished_run", lambda c, e: None if c.in_transaction else runs.get_run(c, other))
    with pytest.raises(start.StartRefused) as refused:
        start.confirm_proposal(conn, proposal, confirmed_digest=proposal["digest"], origin=ORIGIN,
                               board_root=_board_root())
    assert refused.value.reason == "run_unfinished" and refused.value.run_id == other
    assert not list((Path(_board_root()) / "epic-runs").glob("*"))


# --- Width reflects scopes and dependencies ------------------------------------------------

def test_expected_width_reflects_scopes_and_dependencies(tmp_path):
    reader = FakeReader([
        _issue("bd-a", priority=1),
        _issue("bd-b", priority=2),             # overlaps bd-a
        _issue("bd-c", priority=2),
        _issue("bd-d", deps=["bd-c"]),          # waits on a required issue
        _issue("bd-e", deps=["ext-1"]),         # waits on an open issue outside the run
        _issue("bd-f", deps=["ext-2"]),         # its outside dependency is closed
    ], outside={"ext-1": "open", "ext-2": "closed"})
    scopes = {"bd-a": ["src/a"], "bd-b": ["src/a/x.py"], "bd-c": ["src/c"], "bd-d": ["src/d"],
              "bd-e": ["src/e"], "bd-f": ["src/f/"]}
    kw = _kwargs(tmp_path, reader, scopes=scopes, width_limit=5)

    width = start.build_proposal(**kw)["width"]
    assert width["limit"] == 5
    assert width["start_now"] == ["bd-a", "bd-c", "bd-f"] and width["expected"] == 3
    codes = {(r["code"], r["issue_id"]) for r in width["reasons"]}
    assert codes == {("scope_overlap", "bd-b"), ("dependency", "bd-d"), ("dependency", "bd-e")}
    assert any("ext-1 (open)" in r["detail"] for r in width["reasons"])

    capped = start.build_proposal(**{**kw, "width_limit": 2})["width"]
    assert capped["expected"] == 2 and capped["start_now"] == ["bd-a", "bd-c"]
    assert "width_limit" in {r["code"] for r in capped["reasons"]}

    # Once the scopes stop overlapping, the width grows.
    wider = start.build_proposal(**{**kw, "scopes": {**scopes, "bd-b": ["src/b"]}})["width"]
    assert wider["expected"] == 4


def test_unscoped_issues_run_alone_in_the_width(tmp_path):
    reader = FakeReader([_issue("bd-1"), _issue("bd-2")])
    width = start.build_proposal(**_kwargs(tmp_path, reader, scopes={}))["width"]
    assert width["expected"] == 1
    assert {(r["code"], r["issue_id"]) for r in width["reasons"]} == {("unscoped", "bd-1"), ("unscoped", "bd-2")}


# --- A missing scope is surfaced -----------------------------------------------------------

def test_a_missing_scope_is_surfaced_as_an_unresolved_choice(conn, tmp_path):
    reader = FakeReader([
        _issue("bd-1"),
        _issue("bd-2", description="Fix the thing.\nScope: `hermes_cli/x.py`, tests/hermes_cli/"),
    ])
    kw = _kwargs(tmp_path, reader, scopes={})
    proposal = start.build_proposal(**kw)

    by_id = {r["issue_id"]: r for r in proposal["required"]}
    assert by_id["bd-1"]["scope"] == [] and by_id["bd-1"]["scope_source"] is None
    assert by_id["bd-2"]["scope"] == ["hermes_cli/x.py", "tests/hermes_cli"]
    assert by_id["bd-2"]["scope_source"] == "description"
    missing = [q for q in proposal["unresolved"] if q["key"] == "no_scope:bd-1"]
    assert missing == [{"key": "no_scope:bd-1", "issue_id": "bd-1", "blocking": False,
                        "question": "Issue bd-1 has no scope, so it will run alone."}]
    assert not [q for q in proposal["unresolved"] if q["key"] == "no_scope:bd-2"]

    # Confirming it accepts running alone: the requirement is recorded unscoped.
    run_id = _confirm(conn, kw, proposal)
    scopes = dict(conn.execute("SELECT issue_id, scope FROM epic_run_requirements WHERE run_id = ?", (run_id,)))
    assert scopes == {"bd-1": None, "bd-2": json.dumps(["hermes_cli/x.py", "tests/hermes_cli"])}


# --- Probes and blocking choices -----------------------------------------------------------

@pytest.mark.parametrize("probe, message", [
    ({"check": "x", "expected": "y", "where": "laptop"}, "where"),
    ({"check": "x", "expected": "", "where": "checkout"}, "expected"),
    ({"check": "x", "expected": "y", "where": "checkout", "shell": "rm"}, "unknown fields"),
    ({"check": "x", "expected": "y", "where": "checkout", "observer": "ryder"}, "observer"),
    ("run the tests", "object"),
])
def test_a_malformed_probe_is_rejected(tmp_path, probe, message):
    reader = FakeReader([_issue("bd-1")])
    kw = _kwargs(tmp_path, reader, criteria={"bd-1": [{"criterion": "it works", "probe": probe}]})
    with pytest.raises(start.ProposalError, match=message):
        start.build_proposal(**kw)


def test_an_observation_probe_names_its_observer(tmp_path):
    assert start.validate_probe({"check": "UI", "expected": "looks right", "where": "observation"}) == {
        "check": "UI", "expected": "looks right", "where": "observation", "observer": "owner"}


def test_blocking_choices_refuse_the_confirmation(conn, tmp_path):
    reader = FakeReader([_issue("bd-1", criteria="- a\n- b"), _issue("bd-2")])
    kw = _kwargs(tmp_path, reader, criteria={"bd-2": [{"criterion": "on staging", "probe": _probe("staging")}]},
                 default_route=None)
    proposal = start.build_proposal(**kw)
    blocking = {q["key"] for q in proposal["unresolved"] if q["blocking"]}
    assert blocking == {"no_default_route", "no_probe:bd-1#c1", "no_probe:bd-1#c2",
                        "staging_without_grant:bd-2#c1"}
    with pytest.raises(start.StartRefused) as refused:
        start.confirm_proposal(conn, proposal, confirmed_digest=proposal["digest"], origin=ORIGIN,
                               board_root=_board_root())
    assert refused.value.reason == "unresolved"
    assert "grant a staging deploy, or change the probe" in str(refused.value)
    assert _count(conn, "epic_runs") == 0


def test_routes_default_and_per_issue_overrides(tmp_path):
    reader = FakeReader([_issue("bd-1"), _issue("bd-2")])
    claude = CLAUDE
    proposal = start.build_proposal(**_kwargs(tmp_path, reader, route_overrides={"bd-2": claude}))
    assert proposal["routes"] == {"default": ROUTE, "overrides": {"bd-2": claude}}
    assert {r["issue_id"]: r["route"] for r in proposal["required"]} == {"bd-1": ROUTE, "bd-2": claude}
    with pytest.raises(start.ProposalError):
        start.build_proposal(**_kwargs(tmp_path, reader, route_overrides={"bd-9": claude}))


# --- Confirmation writes everything in one transaction ------------------------------------

def test_confirmation_writes_everything_in_one_transaction(conn, tmp_path):
    reader = FakeReader([_issue("bd-1"), _issue("bd-2", deps=["bd-1"])])
    kw = _kwargs(tmp_path, reader, width_limit=3, deploy_grant=True)
    proposal = start.build_proposal(**kw)
    run_id = _confirm(conn, kw, proposal)

    run = runs.get_run(conn, run_id)
    assert json.loads(run["origin"]) == ORIGIN
    assert run["base_sha"] == run["expected_head"] == reader.head_sha
    assert run["repo"] == str(tmp_path.resolve())
    terms = json.loads(run["terms"])
    assert terms["width_limit"] == 3 and terms["digest"] == proposal["digest"]
    assert terms["deploy_grant"] is True and terms["repo"]["staging_target"] == "practice"
    assert terms["card_limits"]["max_turns"] > 0
    assert terms["beads"]["repo_path"] == str(tmp_path.resolve())
    assert adm.width_limit(run["terms"]) == 3

    reqs = {r["issue_id"]: r for r in conn.execute(
        "SELECT * FROM epic_run_requirements WHERE run_id = ?", (run_id,))}
    assert set(reqs) == {"bd-1", "bd-2"}
    assert json.loads(reqs["bd-1"]["scope"]) == ["src/bd-1"]

    snap = snapshot.get_snapshot(conn, run_id)
    assert snap is not None and snapshot.verify_snapshot(snap)
    frozen = json.loads((snap.path / "required-set.json").read_text())
    assert frozen[0]["criteria"][0]["probe"]["where"] == "checkout"
    assert frozen[1]["depends_on"] == ["bd-1"]

    check = beads_health.latest_check(conn, run_id)
    assert check["status"] == "reserved" and runs.action_inputs(check)["trigger"] == "confirmation"
    assert beads_health.beads_admission_refusal(conn, run_id)  # no work until Beads is healthy

    kinds = [e["kind"] for e in runs.list_events(conn, run_id)]
    assert kinds[0] == "run_created" and kinds[-1] == start.CONFIRMED_EVENT
    assert {"snapshot_frozen", "beads_health_requested"} <= set(kinds)
    confirmed = json.loads(runs.list_events(conn, run_id)[-1]["payload"])
    assert confirmed["snapshot_digest"] == snap.digest
    assert confirmed["proposal_digest"] == proposal["digest"]


@pytest.mark.parametrize("fail_at", ["scope", "snapshot", "beads_health"])
def test_a_failed_confirmation_writes_nothing(conn, tmp_path, monkeypatch, fail_at):
    reader = FakeReader([_issue("bd-1")])
    kw = _kwargs(tmp_path, reader)

    def boom(*a, **k):
        raise RuntimeError(f"{fail_at} failed")
    target = {"scope": (adm, "set_requirement_scope"), "snapshot": (snapshot, "freeze_snapshot"),
              "beads_health": (beads_health, "request_beads_health")}[fail_at]
    if fail_at == "beads_health":
        monkeypatch.setattr(*target, boom)
    else:
        real = getattr(*target)

        def after_real(*a, **k):
            real(*a, **k)
            boom()
        monkeypatch.setattr(*target, after_real)

    with pytest.raises(RuntimeError, match=fail_at):
        _confirm(conn, kw)
    for table in ("epic_runs", "epic_run_requirements", "epic_run_actions", "epic_run_events"):
        assert _count(conn, table) == 0, table
    runs_dir = Path(_board_root()) / "epic-runs"
    assert not runs_dir.exists() or not list(runs_dir.iterdir())
    assert _git(tmp_path, "for-each-ref", "refs/heads/epic/er_*").strip() == ""  # no branch left


def test_confirmation_requires_the_originating_chat(conn, tmp_path):
    reader = FakeReader([_issue("bd-1")])
    proposal = start.build_proposal(**_kwargs(tmp_path, reader))
    with pytest.raises(start.ProposalError, match="home"):
        start.confirm_proposal(conn, proposal, confirmed_digest=proposal["digest"],
                               origin={"session_id": "s"}, board_root=_board_root())


# --- Reading Beads -------------------------------------------------------------------------

def test_the_reader_reads_open_children_with_bd(tmp_path):
    calls = []
    children = [_issue("bd-1")]

    def runner(argv, **kw):
        calls.append(argv)
        if argv[1:3] == ["list", "--parent"]:
            return subprocess.CompletedProcess(argv, 0, json.dumps(children), "")
        if argv[1] == "show":
            return subprocess.CompletedProcess(argv, 0, json.dumps([{"id": argv[2], "status": "closed"}]), "")
        if "rev-parse" in argv:
            return subprocess.CompletedProcess(argv, 0, "c" * 40 + "\n", "")
        return subprocess.CompletedProcess(argv, 0, "git@example.invalid:o/r.git\n", "")

    reader = start.RepoReader(str(tmp_path), bd="bd", runner=runner)
    assert reader.open_children(EPIC) == children
    assert reader.statuses(["ext-1"]) == {"ext-1": "closed"}
    assert reader.head("epic/branch") == "c" * 40
    assert reader.identity() == "git@example.invalid:o/r.git"
    listed = next(c for c in calls if c[1] == "list")
    assert listed == ["bd", "list", "--parent", EPIC, "--status", "open,in_progress,blocked",
                      "--limit", "0", "--json"]
    assert not any(c[1] in ("create", "update", "close") for c in calls if c[0] == "bd")


def test_criteria_from_beads_text():
    assert start.criteria_from_text("• changing a term asks again;\n    • one run per epic.") == [
        "changing a term asks again;", "one run per epic."]
    assert start.criteria_from_text("It works.") == ["It works."]
    assert start.criteria_from_text("") == []


# --- The run's own integration branch and the checked-out guard (hermes-agent-dkt.43) ------

def test_confirmation_creates_the_runs_own_integration_branch_at_the_base(conn, tmp_path):
    reader = FakeReader([_issue("bd-1")])
    kw = _kwargs(tmp_path, reader)
    proposal = start.build_proposal(**kw)
    assert proposal["integration"] == {"prefix": "epic/", "branch": "epic/<run id>", "publishes_to": "epic/branch"}

    run_id = _confirm(conn, kw, proposal)

    terms = json.loads(runs.get_run(conn, run_id)["terms"])
    assert terms["integration_branch"] == f"epic/{run_id}"
    assert terms["integration_ref"] == f"refs/heads/epic/{run_id}"
    assert _git(tmp_path, "rev-parse", terms["integration_ref"]).strip() == reader.head_sha
    assert _git(tmp_path, "rev-parse", "refs/heads/epic/branch").strip() == reader.head_sha  # untouched
    from hermes_cli.kanban_run_integrate import integration_ref
    assert integration_ref(runs.get_run(conn, run_id)) == terms["integration_ref"]
    confirmed = json.loads(runs.list_events(conn, run_id)[-1]["payload"])
    assert confirmed["integration_branch"] == f"epic/{run_id}"


def test_the_integration_prefix_comes_from_config(conn, tmp_path, kanban_home):
    (kanban_home / "config.yaml").write_text("kanban:\n  run_integration_prefix: runs/\n")
    reader = FakeReader([_issue("bd-1")])
    kw = _kwargs(tmp_path, reader, kanban_config=None)  # read through the config loader
    assert start.build_proposal(**kw)["integration"]["branch"] == "runs/<run id>"
    run_id = _confirm(conn, kw)
    assert _git(tmp_path, "rev-parse", f"refs/heads/runs/{run_id}").strip() == reader.head_sha

    with pytest.raises(start.ProposalError, match="run_integration_prefix"):
        start.build_proposal(**_kwargs(tmp_path, reader, kanban_config={"run_integration_prefix": "bad..name/"}))


def test_a_fork_branch_checked_out_in_the_owners_working_copy_does_not_block_the_run(conn, tmp_path):
    """The run integrates onto its own branch and never moves the fork branch locally, so the
    usual case, the owner's checkout sitting on the fork branch, must not block a run."""
    reader = FakeReader([_issue("bd-1")])
    kw = _kwargs(tmp_path, reader)
    checkout = tmp_path / "owner-checkout"
    _git(tmp_path, "worktree", "add", "-q", str(checkout), "epic/branch")

    proposal = start.build_proposal(**kw)
    assert not [q for q in proposal["unresolved"] if q["key"].startswith("branch_checked_out:")]
    run_id = _confirm(conn, kw, proposal)
    terms = json.loads(conn.execute("SELECT terms FROM epic_runs WHERE id = ?", (run_id,)).fetchone()["terms"])
    assert terms["integration_branch"] != "epic/branch"


def test_a_branch_being_rebased_counts_as_checked_out(tmp_path):
    from hermes_cli import kanban_run_branches as branches
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "commit", "-q", "--allow-empty", "-m", "base")
    _git(tmp_path, "branch", "feature")
    rebase = tmp_path / ".git" / "rebase-merge"
    rebase.mkdir()
    (rebase / "head-name").write_text("refs/heads/feature\n")  # HEAD is detached meanwhile
    assert branches.checked_out_reason(branches.git_common_dir(str(tmp_path)), "refs/heads/feature") is not None
