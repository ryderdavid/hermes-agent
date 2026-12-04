"""Worker routes for epic runs: the registry, kickoff offers, per-attempt routes and route
changes (hermes-agent-dkt.27, task 6.1).

Spec: beads-epic-runner, design Decision 15; requirements "The route is chosen at kickoff from
qualified routes", "Only approved routes are offered" and "Qualification is per route and per
version".
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_epic_routes as registry
from hermes_cli import kanban_epic_run_routes as rr
from hermes_cli import kanban_epic_run_start as start
from hermes_cli import kanban_epic_runs as runs
from hermes_cli import kanban_epic_snapshot as snapshot
from hermes_cli import kanban_run_admission as adm
from hermes_cli import kanban_run_cards as rc
from tests.hermes_cli.test_kanban_epic_run_start import git_repo

# These tests claim run cards but are not about Beads.
pytestmark = pytest.mark.usefixtures("epic_beads_healthy")

EPIC = "bd-epic"
ORIGIN = {"session_id": "sess-1", "home": "telegram:42"}
CODEX = {"provider": "openai-codex", "model": "gpt-6.2-sol"}
CLAUDE = {"provider": "claude-subscription-directsdk-experimental", "model": "claude-opus-5-5"}
CODEX_URL = "https://chatgpt.com/backend-api/codex"
CLAUDE_URL = "process://claude-subscription-directsdk-experimental"

KANBAN_CONFIG = {"run_routes": {
    "codex": {"provider": "openai-codex", "lane": "host-tools", "adapter": "codex_responses",
              "api_mode": "codex_responses", "approved": True, "endpoint": CODEX_URL,
              "credential_sources": ["hermes-auth-store", "credential_pool"],
              "plan_models": ["gpt-6.2-sol"]},
    "claude": {"provider": "claude-subscription-directsdk-experimental", "lane": "host-tools",
               "adapter": "claude-subscription-directsdk-experimental", "approved": True,
               "endpoint": CLAUDE_URL, "credential_sources": ["process"], "vendor_cli": "claude",
               "plan_models": ["claude-opus-5-5", "claude-sonnet-5"]},
    "lmstudio": {"provider": "local-lmstudio", "lane": "host-tools", "adapter": "chat_completions",
                 "approved": False, "endpoint": "http://127.0.0.1:1234/v1",
                 "credential_sources": ["*"], "plan_models": ["qwen3-coder"]},
}}

# What each provider resolves to on a healthy host (the real resolver reads the sign-in).
RESOLVED = {
    "openai-codex": {"base_url": CODEX_URL, "source": "hermes-auth-store", "api_mode": "codex_responses"},
    "claude-subscription-directsdk-experimental": {"base_url": CLAUDE_URL, "source": "process",
                                                   "api_mode": "chat_completions"},
}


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


@pytest.fixture(autouse=True)
def installed(monkeypatch):
    """What is installed now: the versions ``_qualify`` records (bead 6.2 compares them)."""
    from hermes_cli import kanban_route_versions as versions
    table = {"adapter_version": "0.21.4", "claude": "2.1.0"}

    def probe(adapter, vendor_cli):
        return versions.InstalledVersions(table["adapter_version"], vendor_cli,
                                          table.get(vendor_cli) if vendor_cli else None)
    monkeypatch.setattr(versions, "_PROBE", probe)
    return table


@pytest.fixture
def resolved(monkeypatch):
    """Live config = KANBAN_CONFIG, routes resolve as RESOLVED, and the route check is installed
    (``epic_beads_healthy`` keeps the default checks from installing)."""
    table = copy.deepcopy(RESOLVED)

    def resolve(provider, model):
        if provider not in table:
            raise RuntimeError(f"unknown provider {provider}")
        return table[provider]
    monkeypatch.setattr(registry, "_kanban_config", lambda: copy.deepcopy(KANBAN_CONFIG))
    monkeypatch.setattr(registry, "_RESOLVER", resolve)
    monkeypatch.setitem(adm._CHECKS, rr.CHECK_NAME, (rr.ROUTE_UNAVAILABLE, rr.admission_check))
    return table


def _qualify(conn, route, *, lane="host-tools", passed=True, adapter=None):
    spec = registry.parse_allowlist(KANBAN_CONFIG)[0]
    spec = next(s for s in spec if s.provider == route["provider"])
    return registry.record_qualification(
        conn, provider=route["provider"], model=route["model"], lane=lane,
        adapter=adapter or spec.adapter, adapter_version="0.21.4",
        vendor_cli=spec.vendor_cli, vendor_cli_version="2.1.0" if spec.vendor_cli else None, passed=passed)


# --- Kickoff helpers ------------------------------------------------------------------------

def _issue(iid):
    return {"id": iid, "title": f"title {iid}", "status": "open", "priority": 2, "issue_type": "task",
            "description": "", "acceptance_criteria": "- it works",
            "dependencies": [{"issue_id": iid, "depends_on_id": EPIC, "type": "parent-child"}]}


class FakeReader:
    def __init__(self, issues):
        self.issues = {i["id"]: i for i in issues}

    def epic(self, epic_id):
        return {"id": epic_id, "title": "The epic", "issue_type": "epic"}

    def open_children(self, epic_id):
        return [copy.deepcopy(i) for i in self.issues.values()]

    def statuses(self, ids):
        return {i: "unknown" for i in ids}

    def head(self, branch):
        return self.head_sha

    def identity(self):
        return "https://example.invalid/owner/repo.git"


def _kwargs(tmp_path, issues=("bd-1", "bd-2"), **over):
    change = tmp_path / "change"
    if not change.exists():
        (change / "specs").mkdir(parents=True)
        (change / "design.md").write_text("# Design\n")
    reader = FakeReader([_issue(i) for i in issues])
    reader.head_sha = git_repo(tmp_path)
    probe = {"check": "tests pass", "expected": "exit 0", "where": "checkout", "command": "true"}
    kw = dict(epic_id=EPIC, repo_path=str(tmp_path), fork_branch="epic/branch", deploy_grant=False,
              default_route=CODEX, change_dir=str(change), width_limit=4,
              kanban_config=copy.deepcopy(KANBAN_CONFIG), reader=reader,
              criteria={i: [{"criterion": "it works", "probe": probe}] for i in issues},
              scopes={i: [f"src/{i}"] for i in issues})
    kw.update(over)
    return kw


def _board_root():
    return str(snapshot.board_root_for_db(kb.kanban_db_path()))


def _start(conn, kw):
    proposal = start.propose_run(conn, **kw)
    run_id = start.confirm_start(conn, confirmed_digest=proposal["digest"], origin=ORIGIN,
                                 board_root=_board_root(), **kw)
    cards = {i: rc.create_run_card(conn, run_id=run_id, issue_id=i, title=i, assignee="alice")
             for i in kw["reader"].issues}
    return run_id, cards


def _task(conn, tid):
    return kb.get_task(conn, tid)


def _retry(conn, tid):
    """End the running attempt and make the card ready again."""
    assert kb.reclaim_task(conn, tid, signal_fn=lambda *_: None)
    conn.execute("UPDATE tasks SET status = 'blocked' WHERE id = ?", (tid,))
    assert kb.unblock_task(conn, tid)
    assert _task(conn, tid).status == "ready"


# --- The registry ---------------------------------------------------------------------------

def test_a_route_is_offered_only_when_approved_in_plan_and_qualified(conn):
    _qualify(conn, CODEX)
    catalog = registry.load_catalog(conn, KANBAN_CONFIG)
    assert catalog.status(**CODEX).offered

    claude = catalog.status(**CLAUDE)
    assert (claude.offered, claude.reason) == (False, registry.NOT_QUALIFIED)
    assert "not qualified" in claude.detail and "host-tools" in claude.detail
    off_plan = catalog.status("openai-codex", "gpt-5.5-pro")
    assert off_plan.reason == registry.NOT_IN_PLAN and "not included" in off_plan.detail
    unlisted = catalog.status("openrouter", "anthropic/claude-opus")
    assert unlisted.reason == registry.NOT_APPROVED and "allowlist" in unlisted.detail
    assert catalog.status("local-lmstudio", "qwen3-coder").reason == registry.NOT_APPROVED


def test_the_newest_qualification_record_counts(conn):
    _qualify(conn, CLAUDE)
    assert registry.load_catalog(conn, KANBAN_CONFIG).status(**CLAUDE).offered
    _qualify(conn, CLAUDE, passed=False)
    status = registry.load_catalog(conn, KANBAN_CONFIG).status(**CLAUDE)
    assert status.reason == registry.NOT_QUALIFIED and "failed" in status.detail
    record = registry.current_qualification(conn, CLAUDE["provider"], CLAUDE["model"], "host-tools")
    assert record["vendor_cli"] == "claude" and record["vendor_cli_version"] == "2.1.0"
    assert record["adapter_version"] == "0.21.4"
    # A record for another lane, or with another adapter, does not qualify the route.
    _qualify(conn, CODEX, lane="external-agent")
    assert registry.load_catalog(conn, KANBAN_CONFIG).status(**CODEX).reason == registry.NOT_QUALIFIED
    _qualify(conn, CODEX, adapter="codex_app_server")
    assert "adapter codex_app_server" in registry.load_catalog(conn, KANBAN_CONFIG).status(**CODEX).detail
    with pytest.raises(ValueError, match="version"):
        registry.record_qualification(conn, provider="p", model="m", lane="host-tools", adapter="a",
                                      adapter_version="1", vendor_cli="agy", passed=True)


def test_malformed_or_duplicate_allowlist_entries_are_never_approved():
    config = {"run_routes": {
        "a": {"provider": "openai-codex", "lane": "host-tools", "adapter": "x", "approved": True,
              "endpoint": "https://e", "credential_sources": ["s"], "plan_models": ["m"]},
        "b": {"provider": "openai-codex", "lane": "host-tools", "adapter": "y", "approved": True,
              "endpoint": "https://e", "credential_sources": ["s"], "plan_models": ["m"]},
        "c": {"provider": "local-ollama", "lane": "sideways", "adapter": "x", "approved": True,
              "endpoint": "http://localhost:11434/v1", "credential_sources": ["*"], "plan_models": ["m"]},
        "d": {"provider": "local-lmstudio", "lane": "host-tools", "adapter": "x", "approved": True,
              "credential_sources": ["*"], "plan_models": ["m"]},
    }}
    specs, errors = registry.parse_allowlist(config)
    assert specs == []
    assert set(errors) == {"openai-codex", "local-ollama", "local-lmstudio"}
    catalog = registry.RouteCatalog((), errors, {})
    assert catalog.status("local-lmstudio", "m").reason == registry.INVALID_CONFIG
    assert "endpoint" in catalog.status("local-lmstudio", "m").detail


@pytest.mark.parametrize("runtime, words", [
    ({"base_url": "https://api.openai.com/v1", "source": "hermes-auth-store", "api_mode": "codex_responses"},
     "endpoint https://api.openai.com/v1"),
    ({"base_url": CODEX_URL, "source": "env:OPENAI_API_KEY", "api_mode": "codex_responses"},
     "credential from env:OPENAI_API_KEY"),
    ({"base_url": CODEX_URL, "source": "hermes-auth-store", "api_mode": "chat_completions"},
     "api_mode chat_completions"),
    (RuntimeError("not signed in"), "does not resolve: not signed in"),
    ({"base_url": CODEX_URL + "/", "source": "credential_pool", "api_mode": "codex_responses"}, None),
])
def test_endpoint_credential_source_and_api_mode_are_checked(monkeypatch, runtime, words):
    def resolve(provider, model):
        if isinstance(runtime, Exception):
            raise runtime
        return runtime
    monkeypatch.setattr(registry, "_RESOLVER", resolve)
    spec = next(s for s in registry.parse_allowlist(KANBAN_CONFIG)[0] if s.provider == "openai-codex")
    problem = registry.check_runtime(spec, CODEX["model"])
    assert problem is None if words is None else words in problem


# --- Kickoff: unqualified or unapproved routes are not offered -----------------------------

@pytest.mark.parametrize("override, reason_words", [
    (CLAUDE, "not qualified"),
    ({"provider": "openrouter", "model": "anthropic/claude-opus-5-5"}, "not on the approved-route allowlist"),
    ({"provider": "openai-codex", "model": "gpt-5.5-pro"}, "not included in route codex's plan"),
    ({"provider": "local-lmstudio", "model": "qwen3-coder"}, "not approved"),
])
def test_an_unqualified_or_unapproved_route_is_not_offered(conn, tmp_path, override, reason_words):
    _qualify(conn, CODEX)  # the default route is offered; the override is not
    kw = _kwargs(tmp_path, route_overrides={"bd-2": override})
    proposal = start.propose_run(conn, **kw)

    offered = [(r["provider"], r["model"]) for r in proposal["route_offers"]["offered"]]
    assert offered == [("openai-codex", "gpt-6.2-sol")]
    refused = {(r["provider"], r["model"]): r for r in proposal["route_offers"]["not_offered"]}
    assert reason_words in refused[(override["provider"], override["model"])]["detail"]
    question = next(q for q in proposal["unresolved"] if q["key"] == "route_not_offered:override:bd-2")
    assert question["blocking"] and reason_words in question["question"]
    with pytest.raises(start.StartRefused) as stopped:
        start.confirm_start(conn, confirmed_digest=proposal["digest"], origin=ORIGIN,
                            board_root=_board_root(), **kw)
    assert stopped.value.reason == "unresolved"
    assert conn.execute("SELECT COUNT(*) FROM epic_runs").fetchone()[0] == 0


def test_an_unqualified_default_route_blocks_and_qualifying_it_changes_the_proposal(conn, tmp_path):
    kw = _kwargs(tmp_path)
    proposal = start.propose_run(conn, **kw)
    assert proposal["route_offers"]["offered"] == []
    keys = {q["key"] for q in proposal["unresolved"] if q["blocking"]}
    assert "route_not_offered:default" in keys
    _qualify(conn, CODEX)
    fresh = start.propose_run(conn, **kw)
    assert fresh["digest"] != proposal["digest"]
    assert "route_not_offered:default" not in {q["key"] for q in fresh["unresolved"]}
    # Without the board, build_proposal knows no qualification records: nothing is offered.
    assert start.build_proposal(**kw)["route_offers"]["offered"] == []


# --- Acceptance: two issues on two providers run on their own providers --------------------

def test_two_issues_on_two_providers_run_on_their_own_providers(conn, tmp_path, resolved):
    _qualify(conn, CODEX)
    _qualify(conn, CLAUDE)
    run_id, cards = _start(conn, _kwargs(tmp_path, route_overrides={"bd-2": CLAUDE}))

    for issue_id in ("bd-1", "bd-2"):
        assert kb.claim_task(conn, cards[issue_id]) is not None

    # The route became each card's model and provider (what the worker's policy reads) ...
    one, two = _task(conn, cards["bd-1"]), _task(conn, cards["bd-2"])
    assert (one.provider_override, one.model_override) == (CODEX["provider"], CODEX["model"])
    assert (two.provider_override, two.model_override) == (CLAUDE["provider"], CLAUDE["model"])
    events = [json.loads(r[0]) for r in conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'model_override_set'", (cards["bd-2"],))]
    assert events == [{"model": CLAUDE["model"], "provider": CLAUDE["provider"],
                       "source": rr.ROUTE_EVENT_SOURCE, "run_id": run_id}]
    # ... is recorded on each attempt ...
    assert rr.attempt_route(conn, one.current_run_id) == {**CODEX, "lane": "host-tools",
                                                          "adapter": "codex_responses"}
    assert rr.attempt_route(conn, two.current_run_id)["provider"] == CLAUDE["provider"]
    # ... and status shows each worker's route.
    status = adm.parallelism_status(conn, run_id)
    shown = {w["issue_id"]: (w["route"]["provider"], w["route"]["model"]) for w in status["writers"]}
    assert shown == {"bd-1": (CODEX["provider"], CODEX["model"]), "bd-2": (CLAUDE["provider"], CLAUDE["model"])}


def test_a_retry_stays_on_its_route_even_after_a_hand_edit(conn, tmp_path, resolved):
    _qualify(conn, CODEX)
    _qualify(conn, CLAUDE)
    _run_id, cards = _start(conn, _kwargs(tmp_path, issues=("bd-1",), route_overrides={"bd-1": CLAUDE}))
    tid = cards["bd-1"]
    first = kb.claim_task(conn, tid).current_run_id
    _retry(conn, tid)
    kb.set_model_override(conn, tid, "gpt-6.2-sol", "openai-codex")  # not a confirmed route change

    second = kb.claim_task(conn, tid).current_run_id
    assert second != first
    for attempt in (first, second):
        assert rr.attempt_route(conn, attempt)["provider"] == CLAUDE["provider"]
    assert _task(conn, tid).provider_override == CLAUDE["provider"]


# --- Admission: a withdrawn route admits no work, and status says why ----------------------

def _withdraw_by_failed_qualification(conn, table):
    _qualify(conn, CLAUDE, passed=False)
    return "not qualified"


def _withdraw_by_endpoint(conn, table):
    table[CLAUDE["provider"]] = {**table[CLAUDE["provider"]], "base_url": "https://api.anthropic.com"}
    return "endpoint https://api.anthropic.com"


def _withdraw_by_credential(conn, table):
    table[CLAUDE["provider"]] = {**table[CLAUDE["provider"]], "source": "env:ANTHROPIC_API_KEY"}
    return "env:ANTHROPIC_API_KEY"


@pytest.mark.parametrize("withdraw", [_withdraw_by_failed_qualification, _withdraw_by_endpoint,
                                      _withdraw_by_credential])
def test_a_withdrawn_route_admits_no_work_and_status_says_why(conn, tmp_path, resolved, withdraw):
    _qualify(conn, CODEX)
    _qualify(conn, CLAUDE)
    run_id, cards = _start(conn, _kwargs(tmp_path, route_overrides={"bd-2": CLAUDE}))
    words = withdraw(conn, resolved)

    assert kb.claim_task(conn, cards["bd-2"]) is None
    rejected = json.loads(conn.execute(
        "SELECT payload FROM task_events WHERE task_id = ? AND kind = 'claim_rejected' ORDER BY id DESC",
        (cards["bd-2"],)).fetchone()[0])
    assert rejected["admission"] == rr.ROUTE_UNAVAILABLE and words in rejected["detail"]
    assert kb.claim_task(conn, cards["bd-1"]) is not None  # the other route still runs
    waiting = adm.parallelism_status(conn, run_id)["next_waiting"]
    assert waiting["issue_id"] == "bd-2" and waiting["reason"] == rr.ROUTE_UNAVAILABLE
    assert words in waiting["detail"]


def test_the_default_checks_include_the_route_check(monkeypatch):
    monkeypatch.setattr(adm, "_DEFAULT_CHECKS_INSTALLED", False)
    monkeypatch.setattr(adm, "_CHECKS", {})
    names = {name for name, _reason, _check in adm._registered_checks()}
    assert rr.CHECK_NAME in names
    assert adm._CHECKS[rr.CHECK_NAME][0] == rr.ROUTE_UNAVAILABLE


def test_a_run_without_routes_keeps_the_cards_own_model(conn, resolved):
    run_id = runs.create_run(conn, epic_id=EPIC, terms={})
    with kb.write_txn(conn):
        conn.execute("INSERT INTO epic_run_requirements (run_id, issue_id, title, created_at, updated_at) "
                     "VALUES (?, 'bd-1', 'bd-1', 1, 1)", (run_id,))
    tid = rc.create_run_card(conn, run_id=run_id, issue_id="bd-1", title="bd-1", assignee="alice",
                             model_override="m", provider_override="p")
    task = kb.claim_task(conn, tid)
    assert task is not None and (task.provider_override, task.model_override) == ("p", "m")
    assert rr.attempt_route(conn, task.current_run_id) is None


# --- Acceptance: a changed route forces a new confirmation ---------------------------------

def test_a_changed_route_forces_a_new_confirmation(conn, tmp_path, resolved):
    _qualify(conn, CODEX)
    _qualify(conn, CLAUDE)
    run_id, cards = _start(conn, _kwargs(tmp_path))
    tid = cards["bd-1"]

    change = rr.propose_route_change(conn, run_id, {"bd-1": CLAUDE})
    assert change["changes"] == [{"issue_id": "bd-1", "from": CODEX, "to": CLAUDE}]
    # Asking is not confirming: the next attempt still runs on the confirmed route.
    assert kb.claim_task(conn, tid) is not None
    assert _task(conn, tid).provider_override == CODEX["provider"]
    _retry(conn, tid)

    # A confirmation must name this change's digest ...
    edited = {**change, "changes": [{"issue_id": "bd-1", "from": CODEX,
                                     "to": {"provider": "openai-codex", "model": "x"}}]}
    for c, digest in ((change, "0" * 64), (edited, change["digest"])):
        with pytest.raises(rr.RouteChangeRefused) as refused:
            rr.confirm_route_change(conn, c, confirmed_digest=digest)
        assert refused.value.reason == "proposal_changed"
    # ... and the terms it was proposed against.
    other = rr.propose_route_change(conn, run_id, {"bd-2": CLAUDE})
    rr.confirm_route_change(conn, other, confirmed_digest=other["digest"])
    with pytest.raises(rr.RouteChangeRefused) as refused:
        rr.confirm_route_change(conn, change, confirmed_digest=change["digest"])
    assert refused.value.reason == "proposal_changed"
    assert kb.claim_task(conn, tid) is not None
    assert _task(conn, tid).provider_override == CODEX["provider"]
    _retry(conn, tid)

    # Proposed again and confirmed: the next attempt spawns on the new route.
    change = rr.propose_route_change(conn, run_id, {"bd-1": CLAUDE})
    rr.confirm_route_change(conn, change, confirmed_digest=change["digest"])
    task = kb.claim_task(conn, tid)
    assert (task.provider_override, task.model_override) == (CLAUDE["provider"], CLAUDE["model"])
    assert rr.attempt_route(conn, task.current_run_id)["provider"] == CLAUDE["provider"]
    terms = json.loads(runs.get_run(conn, run_id)["terms"])
    assert terms["routes"]["overrides"] == {"bd-1": CLAUDE, "bd-2": CLAUDE}
    changed = [json.loads(e["payload"]) for e in runs.list_events(conn, run_id) if e["kind"] == rr.CHANGED_EVENT]
    assert [c["changes"][0]["issue_id"] for c in changed] == ["bd-2", "bd-1"]


def test_a_route_change_to_a_route_that_is_not_offered_is_refused(conn, tmp_path, resolved):
    _qualify(conn, CODEX)
    run_id, _cards = _start(conn, _kwargs(tmp_path))
    with pytest.raises(rr.RouteChangeRefused) as refused:
        rr.propose_route_change(conn, run_id, {"bd-1": CLAUDE})
    assert refused.value.reason == "route_not_offered" and "not qualified" in str(refused.value)
    with pytest.raises(rr.RouteChangeRefused) as refused:
        rr.propose_route_change(conn, run_id, {"bd-1": CODEX})
    assert refused.value.reason == "no_change"
    with pytest.raises(start.ProposalError):
        rr.propose_route_change(conn, run_id, {"bd-9": CODEX})
    # Qualified when proposed, withdrawn before the confirmation: refused.
    _qualify(conn, CLAUDE)
    change = rr.propose_route_change(conn, run_id, {"bd-1": CLAUDE})
    _qualify(conn, CLAUDE, passed=False)
    with pytest.raises(rr.RouteChangeRefused) as refused:
        rr.confirm_route_change(conn, change, confirmed_digest=change["digest"])
    assert refused.value.reason == "route_not_offered"
    assert rr.route_for(json.loads(runs.get_run(conn, run_id)["terms"]), "bd-1") == CODEX
