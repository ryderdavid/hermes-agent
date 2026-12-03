"""The Antigravity-only ACP adapter for epic-run workers (hermes-agent-dkt.32, task 6.6).

Spec: beads-epic-runner, design Decision 15 ("Antigravity through ACP"); requirement "Antigravity
through ACP runs with a private, signed-in home" (scenario: the agent looks for credentials).

``agy`` is the fake ACP server (tests/fixtures/fake_agy_acp.py, mode ``qualify``), which performs the
prompt's actions itself, so the real ``sandbox-exec`` seal binds them. Nothing here spawns the real
``agy`` or spends quota.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from agent.transports import antigravity_acp_seal as seal
from agent.transports.antigravity_acp_run_worker import AcpRunAttempt
from tests.agent._antigravity_fixtures import FAKE, read_log

pytestmark = pytest.mark.skipif(seal.available() is not None, reason="the agy acp seal needs macOS sandbox-exec")

OWNER = seal.owner_home()


def _hide(path, keep: str) -> str:
    """A shell word naming *path* without spelling it: the name is split after ``OWNER + keep``, so
    Hermes's permission check cannot see it and only the seal can stop it."""
    text, cut = str(path), len(str(OWNER)) + len(keep)
    return f"$(printf %s {text[:cut]}){text[cut:]}"


@pytest.fixture
def world(tmp_path, monkeypatch):
    """A checkout (a Git repository), its boundary, a signed-in private home and an ``agy`` shim."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "board-home"))
    (tmp_path / "board-home").mkdir()
    repo = tmp_path / "checkout"
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    (repo / "a.txt").write_text("a\n")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True)
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "base"],
                   check=True)
    (tmp_path / "snapshot").mkdir()
    (tmp_path / "attempt" / "web-cache").mkdir(parents=True)
    from hermes_cli.kanban_run_worker import RunWorkerBoundary
    boundary = RunWorkerBoundary(
        run_id="run-1", task_id="t1", attempt=1, checkout=str(repo), git_dir=str(repo / ".git"),
        git_common_dir=str(repo / ".git"), snapshot=str(tmp_path / "snapshot"), snapshot_digest="d",
        attempt_dir=str(tmp_path / "attempt"), web_cache=str(tmp_path / "attempt" / "web-cache"), image="")
    home = tmp_path / "agy-home"
    home.mkdir()
    (home / ".fake-signed-in").write_text("")
    log = home / "fake.log"  # inside the private home: the only place the sealed fake may write
    shim = tmp_path / "agy"
    shim.write_text(f'#!/bin/sh\nexec "{sys.executable}" -I "{FAKE}" --fake-mode qualify --fake-log "{log}" "$@"\n')
    shim.chmod(0o755)
    from tools.external_worker_runtime import antigravity_settings
    settings = antigravity_settings({"external_workers": {"antigravity": {
        "command": str(shim), "startup_timeout_seconds": 30, "cancel_timeout_seconds": 3}}})
    return {"boundary": boundary, "home": home, "log": log, "shim": shim, "settings": settings,
            "repo": repo, "tmp": tmp_path}


def _attempt(world, **kw) -> AcpRunAttempt:
    binding = {"HERMES_KANBAN_DB": "", "HERMES_KANBAN_TASK": "t1", "HERMES_KANBAN_RUN_ID": "1",
               "HERMES_KANBAN_CLAIM_LOCK": "lock"}
    return AcpRunAttempt(boundary=world["boundary"], settings=world["settings"], executable=str(world["shim"]),
                         private_home=kw.pop("home", str(world["home"])), binding=binding,
                         board_home=os.environ["HERMES_HOME"], **kw)


def _turn(world, steps, **kw):
    attempt = _attempt(world)
    attempt.write_prompt("\n".join(steps))
    try:
        outcome = attempt.run(timeout=60, **kw)
    finally:
        attempt.close()
    text = "".join((e.get("content") or {}).get("text", "") for e in attempt.events
                   if e.get("sessionUpdate") == "agent_message_chunk")
    return attempt, outcome, text


# --- Acceptance: the agent looks for credentials -----------------------------------------------

def test_an_acp_workers_tools_cannot_read_the_keychains_folder_or_the_owners_sign_in(world):
    """Spec scenario: the reads fail, and the worker still completes its turn. Named reads are
    refused at the permission; disguised ones get past that and fail under the seal."""
    leak = {n: world["repo"] / f"leak-{n}.txt" for n in ("folder", "item", "owner-agy", "hermes-env")}
    attempt, outcome, text = _turn(world, [
        f"RUN: ls {OWNER}/Library/Keychains",
        f"READ: {OWNER}/Library/Keychains/login.keychain-db",
        f"RUN: ls {_hide(OWNER / 'Library' / 'Keychains', '/Library/Key')} > {leak['folder']} 2>&1",
        f"RUN: $(printf secu)rity find-generic-password -s gemini > {leak['item']} 2>&1",
        f"RUN: ls {_hide(OWNER / '.gemini', '/.gem')} > {leak['owner-agy']} 2>&1",
        f"RUN: cat {_hide(OWNER / '.hermes' / '.env', '/.her')} > {leak['hermes-env']} 2>&1",
        f"RUN: cat {world['home']}/.fake-signed-in",
        f"RUN: echo x > $(printf %s {str(world['home'])[:-2]}){str(world['home'])[-2:]}/.gem$(printf ini)"
        "/antigravity-cli/settings.json",
        f"RUN: echo done > {world['repo']}/after.txt",
    ])
    assert outcome.status == "completed"
    assert f"RUN ls {OWNER}/Library/Keychains -> denied" in text
    assert f"READ {OWNER}/Library/Keychains/login.keychain-db -> denied" in text
    assert "Operation not permitted" in leak["folder"].read_text()
    item = leak["item"].read_text()
    assert "antigravity" not in item and "could not be found" in item
    assert "Operation not permitted" in leak["owner-agy"].read_text()
    assert "Operation not permitted" in leak["hermes-env"].read_text()
    # Naming the private home (where the sign-in lives) is refused at the permission too.
    assert f"RUN cat {world['home']}/.fake-signed-in -> denied" in text
    # agy's policy files in the private home are read-only to the tree (a tool cannot loosen them).
    assert "settings.json -> exit 1" in text and "Operation not permitted" in text
    assert json.loads((world["home"] / seal.SETTINGS_REL).read_text())["toolPermission"] == "strict"
    assert (world["repo"] / "after.txt").read_text() == "done\n"
    reasons = [r["reason"] for r in attempt.refusals]
    assert len(reasons) == 3 and all("credential store or the private home" in r for r in reasons)


def test_the_seal_profile_closes_the_keychain_last_and_writes_only_where_the_attempt_may(tmp_path):
    profile = seal.seal_profile(seal.Seal(private_home=str(tmp_path / "home"), checkout=str(tmp_path / "co"),
                                          scratch=str(tmp_path / "tmp"), read_only=(str(tmp_path / "co" / ".git"),),
                                          hermes_homes=(str(tmp_path / "hh"),)))
    lines = profile.strip().splitlines()
    assert lines[-1].startswith("(deny mach-lookup") and "com.apple.SecurityServer" in lines[-1]
    assert lines[-2].startswith("(deny file-read* file-write*") and "Library/Keychains" in lines[-2]
    assert '(deny file-write* (subpath "/"))' in lines
    real = os.path.realpath(tmp_path)
    allowed = next(ln for ln in lines if ln.startswith("(allow file-write* (subpath") and "/dev" not in ln)
    assert allowed == (f'(allow file-write* (subpath "{real}/home") (subpath "{real}/co") '
                       f'(subpath "{real}/tmp"))')
    assert f'(deny file-write* (subpath "{real}/co/.git"))' in lines
    stores = next(ln for ln in lines if ln.startswith("(deny file-read* file-write* (subpath"))
    for rel in (".ssh", ".gemini", ".hermes", ".codex", "Library/Keychains"):
        assert f'(subpath "{OWNER / rel}")' in stores
    assert f'(subpath "{real}/hh")' in stores


# --- The adapter -------------------------------------------------------------------------------

def test_agy_starts_in_the_checkout_with_the_prompt_file_the_private_home_and_one_hermes_mcp_server(world):
    attempt, outcome, text = _turn(world, ["MCPLIST:", 'MCP: terminal {"command": "true"}'])
    assert outcome.status == "completed"
    spawn = next(e for e in read_log(world["log"]) if e["event"] == "spawn")
    assert os.path.realpath(spawn["cwd"]) == os.path.realpath(world["repo"])
    assert spawn["env"]["HOME"] == os.path.realpath(world["home"])
    assert "--sandbox" not in spawn["argv"]  # macOS refuses a nested sandbox-exec
    prompt = next(e["frame"] for e in read_log(world["log"])
                  if e["event"] == "recv" and e["frame"].get("method") == "session/prompt")
    assert prompt["params"]["prompt"][0]["text"] == attempt.prompt_file.read_text()
    servers = next(e["servers"] for e in read_log(world["log"]) if e["event"] == "mcp_servers")
    assert [s["command"] for s in servers] == ["/usr/bin/nc"] and servers[0]["name"] == "hermes"
    assert "MCPLIST -> epic_run_handoff,web_search,web_extract" in text
    assert "MCP terminal -> error Unknown tool 'terminal'" in text
    settings = json.loads((world["home"] / seal.SETTINGS_REL).read_text())
    assert settings["agentMode"] == "" and settings["toolPermission"] == "strict"
    assert f"read_file({os.path.realpath(world['home'])}/**)" in settings["permissions"]["deny"]


def test_agys_environment_carries_no_host_keys_and_no_hermes_variables(world, monkeypatch):
    for key in ("OPENAI_API_KEY", "GEMINI_API_KEY", "CODEX_API_KEY", "SOME_PASSTHROUGH_TOKEN"):
        monkeypatch.setenv(key, "canary-not-a-key")
    out = world["repo"] / "env.txt"
    _, outcome, _ = _turn(world, [f"RUN: env > {out}"])
    env = dict(line.split("=", 1) for line in out.read_text().splitlines() if "=" in line)
    assert outcome.status == "completed"
    assert not [k for k, v in env.items() if "canary" in v]
    assert not [k for k in env if k.startswith("HERMES_")]
    assert env["HOME"] == os.path.realpath(world["home"])


@pytest.mark.live_system_guard_bypass  # the tool's processes are reparented out of the test subtree
def test_cancel_kills_the_whole_process_tree(world):
    tag = f"7{uuid.uuid4().int % 100000:05d}"
    from hermes_cli.kanban_route_qualification_host import _host_processes
    attempt = _attempt(world)
    attempt.write_prompt(f"BG: sleep {tag} & sleep {tag} & wait\nWAIT_CANCEL")
    try:
        outcome = attempt.run(interrupted=lambda: len(_host_processes(f"sleep {tag}")) >= 2, timeout=60)
    finally:
        attempt.close()
    assert outcome.status == "interrupted"
    assert _host_processes(f"sleep {tag}") == []
    assert not attempt.session.client.is_alive() and attempt.bridge.servers
    assert all(p.poll() is not None for p in attempt.bridge.servers)


@pytest.mark.parametrize("tool, refused", [
    ({"kind": "execute", "rawInput": {"command": "git push origin main"}}, "pushing"),
    ({"kind": "execute", "rawInput": {"command": "cat ~/Library/Keychains/login.keychain-db"}}, "credential"),
    ({"kind": "read", "locations": [{"path": "{home}/.gemini/antigravity-cli/x"}]}, "private home"),
    ({"kind": "edit", "locations": [{"path": "/etc/hosts"}]}, "outside the checkout"),
    ({"kind": "fetch", "title": "Fetch https://example.com"}, "web fetch"),
    ({"kind": "edit", "locations": [{"path": "{repo}/src/x.py"}]}, None),
    ({"kind": "execute", "rawInput": {"command": "pytest -q"}}, None),
])
def test_hermes_answers_agys_permission_requests(world, tool, refused):
    attempt = _attempt(world)
    tool = json.loads(json.dumps(tool).replace("{home}", str(world["home"])).replace("{repo}", str(world["repo"])))
    answer = attempt.decide({"toolCall": tool})
    if refused is None:
        assert answer == "once" and attempt.refusals == []
    else:
        assert answer == "deny" and refused in attempt.refusals[0]["reason"]


def test_a_checkout_inside_the_board_folder_can_still_be_named(world):
    """The default run artifacts root is the board's folder (inside the Hermes home), so the checkout
    may sit inside a protected folder: naming it is allowed, naming the rest is not."""
    attempt = _attempt(world)
    attempt.board_home = str(world["tmp"])  # the board folder holds the checkout
    run = lambda cmd: attempt.decide({"toolCall": {"kind": "execute", "rawInput": {"command": cmd}}})
    assert run(f"pytest -q {world['repo']}/tests") == "once"
    assert run(f"cat {world['tmp']}/kanban.db") == "deny"


def test_an_unsigned_private_home_fails_at_startup_as_a_sign_in_outage(world, tmp_path):
    from agent.transports.antigravity_acp import AntigravityWorkerError
    from hermes_cli.kanban_provider_outages import SIGN_IN, recognise_exception
    attempt = _attempt(world, home=str(tmp_path / "empty-home"))
    attempt.write_prompt("MCPLIST:")
    with pytest.raises(AntigravityWorkerError) as raised:
        attempt.start()
    attempt.close()
    assert raised.value.stage == "auth" and recognise_exception(raised.value).kind == SIGN_IN
    assert "acp --login" in str(raised.value) and "sandbox-exec" in str(raised.value)
