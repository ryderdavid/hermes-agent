"""The owner's chat proposes and confirms an epic run (hermes-agent-dkt.41).

Spec: beads-epic-runner, design Decisions 2 and 14; requirement "A person starts each run with
one bound confirmation". A scripted fake chat model drives the real tool-dispatch layer
(``model_tools.handle_function_call``) the way a chat agent would: it calls the tools, reads their
results, shows the person the proposal and acts on the person's next message. Beads and Git are
real, disposable repositories under the test's temp folder; the board is a temp Hermes home.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_epic_run_entry as entry
from hermes_cli import kanban_epic_runs as runs

BD = shutil.which("bd") or next((p for p in ("/opt/homebrew/bin/bd", "/usr/local/bin/bd")
                                  if os.access(p, os.X_OK)), None)
pytestmark = pytest.mark.skipif(BD is None, reason="bd is not installed")

SESSION = "chat-owner-1"
ROUTE = {"provider": "openai-codex", "model": "gpt-5.5"}
OTHER_ROUTE = {"provider": "claude-subscription", "model": "claude-opus"}


# --------------------------------------------------------------------------
# A disposable Beads repository and a temp Hermes home with a stored chat
# --------------------------------------------------------------------------

def _run(argv, cwd, env):
    proc = subprocess.run(argv, cwd=cwd, env=env, capture_output=True, text=True, timeout=180,
                          stdin=subprocess.DEVNULL, check=False)
    assert proc.returncode == 0, f"{argv}: {proc.stderr or proc.stdout}"
    return proc.stdout.strip()


@pytest.fixture(scope="module")
def beads_repo(tmp_path_factory):
    """``(repo, env, epic, [child ids])``: a git repository with a Beads epic of two issues."""
    root = tmp_path_factory.mktemp("epic-start").resolve()
    home = root / "home"
    (home / ".config" / "bd").mkdir(parents=True)
    (home / ".config" / "bd" / "config.yaml").write_text("metrics:\n  disabled: true\n  notice_shown: true\n")
    (home / ".gitconfig").write_text("[user]\n\tname = Test\n\temail = test@example.invalid\n"
                                     "[init]\n\tdefaultBranch = main\n")
    env = {**os.environ, "HOME": str(home), "TMPDIR": str(root), "GIT_CONFIG_NOSYSTEM": "1",
           "BD_NON_INTERACTIVE": "1",
           "PATH": os.pathsep.join([str(Path(BD).parent), "/usr/bin", "/bin", os.environ.get("PATH", "")])}
    repo = root / "app"
    _run(["git", "init", "-q", str(repo)], root, env)
    change = repo / "openspec" / "changes" / "fold-composer"
    (change / "specs").mkdir(parents=True)
    (change / "design.md").write_text("# Design\n")
    _run(["git", "add", "-A"], repo, env)
    _run(["git", "commit", "-q", "-m", "init"], repo, env)
    _run([BD, "init", "--non-interactive", "--prefix", "app", "--skip-agents", "--skip-hooks"], repo, env)
    epic = _run([BD, "create", "Fold the composer", "--type", "epic", "--silent"], repo, env).splitlines()[-1]
    a = _run([BD, "create", "Composer folds on small screens", "--parent", epic, "--silent",
              "--acceptance", "- the composer folds below 600px", "-d", "Scope: src/composer"],
             repo, env).splitlines()[-1]
    b = _run([BD, "create", "Remember the folded state", "--parent", epic, "--silent",
              "--acceptance", "- the folded state survives a reload", "-d", "Scope: src/state"],
             repo, env).splitlines()[-1]
    return repo, env, epic, [a, b]


@pytest.fixture
def chat(beads_repo, tmp_path, monkeypatch):
    """A temp Hermes home with a stored chat session and a fresh board; bd sees the sandbox."""
    from hermes_state import SessionDB
    repo, env, epic, children = beads_repo
    hermes_home = tmp_path / ".hermes"
    hermes_home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    for var in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_DB", "HERMES_KANBAN_RUN_ID", "HERMES_KANBAN_BOARD",
                "HERMES_EPIC_RUN_WORKER"):
        monkeypatch.delenv(var, raising=False)
    for key in ("HOME", "TMPDIR", "GIT_CONFIG_NOSYSTEM", "BD_NON_INTERACTIVE", "PATH"):
        monkeypatch.setenv(key, env[key])
    monkeypatch.setenv("TERMINAL_CWD", str(repo))  # the chat's working directory is the repository
    from tests._fixtures.epic_routes import append_codex_route, qualify_codex
    append_codex_route(hermes_home / "config.yaml")  # the default route must be approved and qualified
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    with kbc.connect_closing() as conn:
        qualify_codex(conn)
    db = SessionDB(db_path=hermes_home / "state.db")
    db.create_session(SESSION, source="cli")
    db.close()
    import tools.epic_run_start_tool
    # A new epic for each test: other tests' runs and pending proposals live on other boards.
    return {"repo": repo, "env": env, "epic": epic, "children": children, "home": hermes_home}


def _runs():
    with kbc.connect_closing() as conn:
        return conn.execute("SELECT * FROM epic_runs").fetchall()


# --------------------------------------------------------------------------
# The scripted chat model and the agent loop around the real dispatch layer
# --------------------------------------------------------------------------

def call(name, args):
    return ("tool", name, args)


def say(text):
    return ("say", text)


def last_result(messages, tool):
    for message in reversed(messages):
        if message["role"] == "tool" and message["name"] == tool:
            return json.loads(message["content"])
    raise AssertionError(f"no {tool} result yet")


def digest_the_person_saw(messages):
    """The digest in the last proposal the assistant showed the person."""
    for message in reversed(messages):
        if message["role"] == "assistant" and (m := re.search(r"Digest: ([0-9a-f]{12})\.", message.get("content", ""))):
            return m.group(1)
    raise AssertionError("the person was never shown a proposal")


class Chat:
    """One chat: the person's messages, a scripted model's steps per turn, the real dispatch."""

    def __init__(self, session_id=SESSION):
        self.session_id = session_id
        self.messages: list[dict] = []
        self.turns = 0

    def turn(self, user_text, steps):
        import model_tools
        self.turns += 1
        turn_id = f"{self.session_id}:turn-{self.turns}"
        self.messages.append({"role": "user", "content": user_text})
        for step in steps:
            kind, *rest = step(self.messages)
            if kind == "say":
                self.messages.append({"role": "assistant", "content": rest[0]})
                return rest[0]
            name, args = rest
            self.messages.append({"role": "assistant", "tool_call": {"name": name, "arguments": args}})
            result = model_tools.handle_function_call(name, args, task_id="chat", session_id=self.session_id,
                                                      turn_id=turn_id)
            self.messages.append({"role": "tool", "name": name, "content": result})
        raise AssertionError("the model never answered the person")


def _filled(chat_fx, *, route=ROUTE):
    """What a model fills after the first proposal: a probe per Beads criterion, a route, the change."""
    def step(messages):
        seen = last_result(messages, "epic_run_propose")
        criteria = {req["issue_id"]: [{"criterion": c["text"], "probe": {
            "check": f"the focused test for {req['issue_id']} passes", "expected": "exit 0",
            "where": "checkout", "command": "scripts/run_tests.sh tests/ui"}} for c in req["criteria"]]
            for req in seen["proposal"]["required"]}
        return call("epic_run_propose", {"revise": seen["digest"], "criteria": criteria, "default_route": route,
                                         "change_dir": "openspec/changes/fold-composer"})
    return step


def _propose_turn(chat_fx):
    """The model's first turn on "implement epic X and deploy it to staging"."""
    return [
        lambda m: call("epic_run_propose", {"epic_id": chat_fx["epic"], "staging_target": "practice",
                                            "deploy_grant": True}),
        _filled(chat_fx),
        lambda m: say(last_result(m, "epic_run_propose")["text"]),
    ]


def _confirm_turn():
    return [
        lambda m: call("epic_run_confirm", {"digest": digest_the_person_saw(m)}),
        lambda m: say(last_result(m, "epic_run_confirm")["text"]),
    ]


# --------------------------------------------------------------------------
# Acceptance
# --------------------------------------------------------------------------

def test_a_one_sentence_request_produces_a_proposal(chat):
    conversation = Chat()
    shown = conversation.turn(f"implement epic {chat['epic']} and deploy it to staging", _propose_turn(chat))

    first = json.loads(next(m for m in conversation.messages if m["role"] == "tool")["content"])
    assert first["outcome"] == "proposed"
    # Read from Beads: the epic's issues and their criteria, before the model filled anything.
    assert [r["issue_id"] for r in first["proposal"]["required"]] == sorted(chat["children"])
    assert any("no probe" in q for q in first["blocking"])
    assert first["proposal"]["repo"]["path"] == str(chat["repo"])  # the chat's working directory

    head = subprocess.run(["git", "-C", str(chat["repo"]), "rev-parse", "HEAD"], capture_output=True,
                          text=True, env=chat["env"], check=True).stdout.strip()
    for words in (f"Proposal to run epic {chat['epic']} (Fold the composer).", f"Repository: {chat['repo']}",
                  f"Fork branch: main at {head[:12]}.", "Staging: practice; deploy to staging granted.",
                  "Worker route: openai-codex / gpt-5.5.", "Composer folds on small screens",
                  "the composer folds below 600px: probe: the focused test", "runs on a checkout",
                  "scope src/composer", "Expected width: 2 of", "Unresolved: none.",
                  "Nothing starts until you confirm this exact proposal."):
        assert words in shown, (words, shown)
    assert re.search(r"Digest: [0-9a-f]{12}\.", shown)
    assert _runs() == []  # a proposal starts nothing


def test_confirming_that_exact_proposal_creates_the_run(chat):
    conversation = Chat()
    conversation.turn(f"implement epic {chat['epic']} and deploy it to staging", _propose_turn(chat))
    proposal = last_result(conversation.messages, "epic_run_propose")["proposal"]

    reply = conversation.turn("yes, start it", _confirm_turn())

    result = last_result(conversation.messages, "epic_run_confirm")
    assert result["outcome"] == "started" and f"Run {result['run_id']} started" in reply
    # The status path is the chat command, never a CLI (hermes-agent-dkt.67).
    assert "type /epic status in this chat" in result["text"] and "not a terminal" in result["text"]
    [run] = _runs()
    assert run["id"] == result["run_id"] and run["epic_id"] == chat["epic"]
    assert json.loads(run["origin"]) == {"session_id": SESSION, "home": str(chat["home"].resolve())}
    assert run["base_sha"] == proposal["repo"]["base_sha"]
    terms = json.loads(run["terms"])
    assert terms["digest"] == proposal["digest"] and terms["deploy_grant"] is True
    assert terms["repo"]["staging_target"] == "practice"
    assert [r["issue_id"] for r in terms["required"]] == sorted(chat["children"])
    assert all(c["probe"]["where"] == "checkout" for r in terms["required"] for c in r["criteria"])
    with kbc.connect_closing() as conn:
        assert {r[0] for r in conn.execute("SELECT issue_id FROM epic_run_requirements")} == set(chat["children"])
        assert [e["kind"] for e in runs.list_events(conn, run["id"])][-1] == "run_confirmed"


def test_the_model_cannot_confirm_in_the_turn_that_proposed(chat):
    conversation = Chat()
    steps = _propose_turn(chat)[:2] + [
        lambda m: call("epic_run_confirm", {"digest": last_result(m, "epic_run_propose")["short_digest"]}),
        lambda m: say(last_result(m, "epic_run_confirm")["text"]),
    ]
    reply = conversation.turn(f"implement epic {chat['epic']} and deploy it to staging", steps)
    assert last_result(conversation.messages, "epic_run_confirm")["reason"] == "not_answered"
    assert "has not answered it" in reply and _runs() == []


def test_editing_a_term_forces_reconfirmation(chat):
    conversation = Chat()
    conversation.turn(f"implement epic {chat['epic']} and deploy it to staging", _propose_turn(chat))
    first = digest_the_person_saw(conversation.messages)

    # The person edits a term; the model proposes again from the shown proposal.
    conversation.turn("use claude-opus for the workers instead", [
        lambda m: call("epic_run_propose", {"revise": first, "default_route": OTHER_ROUTE}),
        lambda m: say(last_result(m, "epic_run_propose")["text"]),
    ])
    second = digest_the_person_saw(conversation.messages)
    assert second != first and "Worker route: claude-subscription / claude-opus." in conversation.messages[-1]["content"]

    # A yes to the earlier proposal starts nothing: it was replaced.
    reply = conversation.turn("yes", [
        lambda m: call("epic_run_confirm", {"digest": first}),
        lambda m: say(last_result(m, "epic_run_confirm")["text"]),
    ])
    assert last_result(conversation.messages, "epic_run_confirm")["reason"] == "unknown_proposal"
    assert "not the latest proposal shown in this chat" in reply and _runs() == []

    conversation.turn("yes, the claude-opus one", _confirm_turn())
    [run] = _runs()
    assert json.loads(run["terms"])["routes"]["default"] == OTHER_ROUTE


def test_a_change_in_beads_before_the_yes_asks_again(chat):
    conversation = Chat()
    conversation.turn(f"implement epic {chat['epic']} and deploy it to staging", _propose_turn(chat))
    seen = digest_the_person_saw(conversation.messages)
    child = chat["children"][0]
    _run([BD, "update", child, "--title", "Composer folds on every screen"], chat["repo"], chat["env"])
    try:
        reply = conversation.turn("yes", _confirm_turn())
        result = last_result(conversation.messages, "epic_run_confirm")
        assert result["reason"] == "proposal_changed" and _runs() == []
        assert "the required issues, their descriptions, criteria, probes or scopes" in reply
        assert "Composer folds on every screen" in reply and result["short_digest"] != seen
        assert f"Digest: {result['short_digest']}." in reply

        conversation.turn("yes, start the new one", _confirm_turn())
        [run] = _runs()
        assert json.loads(run["terms"])["digest"] == result["digest"]
    finally:
        _run([BD, "update", child, "--title", "Composer folds on small screens"], chat["repo"], chat["env"])


def test_refusals_are_plain_words(chat):
    conversation = Chat()
    # Blocking choices: the first proposal has no probes, no route and no change folder.
    conversation.turn(f"implement epic {chat['epic']}", [
        lambda m: call("epic_run_propose", {"epic_id": chat["epic"]}),
        lambda m: say(last_result(m, "epic_run_propose")["text"]),
    ])
    shown = conversation.messages[-1]["content"]
    assert "must be settled before the run can start: No default worker route is chosen." in shown
    assert "No OpenSpec change folder is named" in shown and "has no probe" in shown
    reply = conversation.turn("yes", _confirm_turn())
    assert last_result(conversation.messages, "epic_run_confirm")["reason"] == "unresolved"
    assert reply.startswith("The run did not start: these must be settled first:")
    assert "  - No default worker route is chosen." in reply and _runs() == []

    # One unfinished run per epic: a second request points to the first run.
    conversation.turn("fill it in", [_filled(chat), lambda m: say(last_result(m, "epic_run_propose")["text"])])
    conversation.turn("yes", _confirm_turn())
    [run] = _runs()
    again = Chat()
    reply = again.turn(f"implement epic {chat['epic']}", [
        lambda m: call("epic_run_propose", {"epic_id": chat["epic"]}),
        lambda m: say(last_result(m, "epic_run_propose")["text"]),
    ])
    assert reply == (f"The run did not start: epic {chat['epic']} already has an unfinished run, {run['id']} "
                     "(active). Use that run (/epic status) instead of starting another.")

    # A digest this chat never saw, and an epic Beads does not have.
    reply = again.turn("confirm 0123456789ab", [
        lambda m: call("epic_run_confirm", {"digest": "0123456789ab"}),
        lambda m: say(last_result(m, "epic_run_confirm")["text"]),
    ])
    assert "0123456789ab is not the latest proposal shown in this chat" in reply
    reply = again.turn("implement epic app-nope", [
        lambda m: call("epic_run_propose", {"epic_id": "app-nope"}),
        lambda m: say(last_result(m, "epic_run_propose")["text"]),
    ])
    assert reply == "No proposal: Beads has no issue app-nope in this repository"


def test_another_chat_cannot_confirm_this_chats_proposal(chat):
    from hermes_state import SessionDB
    db = SessionDB(db_path=chat["home"] / "state.db")
    db.create_session("chat-other", source="cli")
    db.close()
    mine = Chat()
    mine.turn(f"implement epic {chat['epic']} and deploy it to staging", _propose_turn(chat))
    other = Chat("chat-other")
    other.messages = list(mine.messages)  # even with the digest in hand
    other.turn("yes", _confirm_turn())
    assert last_result(other.messages, "epic_run_confirm")["reason"] == "unknown_proposal"
    assert _runs() == []


# --------------------------------------------------------------------------
# A run worker cannot call the tools
# --------------------------------------------------------------------------

def test_a_run_worker_cannot_call_the_tools(chat, monkeypatch):
    import model_tools
    from tools import run_worker_policy as policy
    conversation = Chat()
    conversation.turn(f"implement epic {chat['epic']} and deploy it to staging", _propose_turn(chat))
    digest = digest_the_person_saw(conversation.messages)

    with kbc.connect_closing() as conn:
        card = kb.create_task(conn, title="run card")
    monkeypatch.setenv(policy.RUN_WORKER_ENV, "1")
    monkeypatch.setenv("HERMES_KANBAN_DB", str(kb.kanban_db_path()))
    monkeypatch.setenv("HERMES_KANBAN_TASK", card)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", "1")
    for name, args in (("epic_run_confirm", {"digest": digest}),
                       ("epic_run_propose", {"epic_id": chat["epic"]})):
        result = json.loads(model_tools.handle_function_call(name, args, task_id="w", session_id=SESSION,
                                                             turn_id="worker-turn"))
        assert "not available to epic-run workers" in result["error"]
    assert _runs() == []
    with kbc.connect_closing() as conn:
        refused = [json.loads(r[0])["tool"] for r in conn.execute(
            "SELECT payload FROM task_events WHERE task_id = ? AND kind = ?", (card, policy.REFUSAL_EVENT))]
    assert refused == ["epic_run_confirm", "epic_run_propose"]

    # Not offered either: a run worker's tool list has neither tool, an owner's chat has both.
    offered = {d["function"]["name"] for d in model_tools.get_tool_definitions(
        enabled_toolsets=["hermes-cli", *policy.RUN_WORKER_TOOLSETS], quiet_mode=True)}
    assert not offered & {"epic_run_propose", "epic_run_confirm"}
    assert not {"epic_run_propose", "epic_run_confirm"} & policy.ALLOWED_TOOLS


def test_an_owners_chat_is_offered_the_tools(chat):
    import model_tools
    offered = {d["function"]["name"] for d in model_tools.get_tool_definitions(
        enabled_toolsets=["hermes-cli"], quiet_mode=True)}
    assert {"epic_run_propose", "epic_run_confirm"} <= offered


def test_a_kanban_worker_is_not_offered_the_tools(chat, monkeypatch):
    from tools.epic_run_start_tool import owner_chat_only
    assert owner_chat_only()
    monkeypatch.setenv("HERMES_KANBAN_TASK", "t_1")
    assert not owner_chat_only()


def _offered_on_hermes_cli(disabled=None) -> set:
    import model_tools
    return {d["function"]["name"] for d in model_tools.get_tool_definitions(
        enabled_toolsets=["hermes-cli"], disabled_toolsets=disabled, quiet_mode=True)} & {
        "epic_run_propose", "epic_run_confirm"}


def test_a_cron_run_is_not_offered_the_tools(chat, monkeypatch):
    # hermes-cron carries the core tools (hermes-agent-0ee.2). A cron run's agent is built with the
    # scheduler's denylist, which strips the toolset even from a per-job hermes-cli list; and the
    # handler's check refuses inside a cron session (the scheduler sets HERMES_CRON_SESSION).
    from cron.scheduler import _resolve_cron_disabled_toolsets
    from gateway.session_context import _VAR_MAP
    from tools.epic_run_start_tool import owner_chat_only
    assert _offered_on_hermes_cli()
    for cfg in ({}, {"cron": {"allow_agent_scheduling": True}}):
        assert not _offered_on_hermes_cli(_resolve_cron_disabled_toolsets(cfg))
    token = _VAR_MAP["HERMES_CRON_SESSION"].set("1")
    try:
        assert not owner_chat_only()
    finally:
        _VAR_MAP["HERMES_CRON_SESSION"].reset(token)
    monkeypatch.setenv("HERMES_CRON_SESSION", "1")  # standalone cron entrypoints use the process env
    assert not owner_chat_only()


def test_a_delegate_child_is_not_offered_the_tools(chat):
    from agent.delegation_context import delegated_child_context
    from tools.epic_run_start_tool import owner_chat_only
    assert _offered_on_hermes_cli()
    with delegated_child_context("child-1"):
        assert not owner_chat_only()
        assert not _offered_on_hermes_cli()


# --------------------------------------------------------------------------
# /epic start <epic> [repo]
# --------------------------------------------------------------------------

def test_epic_start_proposes_for_the_chat_and_the_agent_confirms_it(chat):
    origin = {"session_id": SESSION, "home": str(chat["home"])}
    reply = entry.start_command(f"{chat['epic']} {chat['repo']}", origin=origin)
    assert reply.startswith(f"Proposal to run epic {chat['epic']} (Fold the composer).")
    assert "must be settled before the run can start: No default worker route is chosen." in reply
    short = re.search(r"Digest: ([0-9a-f]{12})\.", reply).group(1)
    assert f'say "confirm {short}" to start exactly this.' in reply

    # The person tells the agent what to fill; it revises the /epic start proposal, shows it, then
    # confirms after the person's yes.
    conversation = Chat()
    conversation.messages.append({"role": "assistant", "content": reply})
    conversation.turn("route codex, probes from the criteria, change fold-composer", [
        lambda m: call("epic_run_propose", {"revise": short}),
        _filled(chat),
        lambda m: say(last_result(m, "epic_run_propose")["text"]),
    ])
    conversation.turn("yes", _confirm_turn())
    [run] = _runs()
    assert run["epic_id"] == chat["epic"] and json.loads(run["origin"])["session_id"] == SESSION


def test_epic_start_needs_an_epic_and_a_repository(chat, monkeypatch):
    origin = {"session_id": SESSION, "home": str(chat["home"])}
    assert entry.start_command("", origin=origin) == "Usage: /epic start <epic> [repo path]"
    assert entry.start_command(chat["epic"], origin=origin) == (
        "No proposal: Name the repository that holds the epic's Beads issues.")
    assert entry.start_command(f"{chat['epic']} /nonexistent/repo", origin=origin) == (
        "No proposal: The repository /nonexistent/repo does not exist on this machine.")
