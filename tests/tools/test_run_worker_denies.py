"""Run-worker fixed hard denies (hermes-agent-dkt.7).

Spec: beads-epic-runner Durability Decision 5; kanban-unattended-durability requirement
"Workers cannot run destructive or publishing commands". Pushing, force operations,
``reset --hard``, ``clean -f``, branch deletion, deploying, reading credential stores and the goal's
never list are refused for run-card workers, at dispatch (all allowlisted tools) and again in the
terminal and approval layer (tests/tools/test_run_worker_approval_layer.py). Ordinary workers are
unchanged.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from tools import run_worker_policy as policy
from tools.run_worker_denies import NEVER_ENV, command_deny, credential_path_deny

@pytest.fixture(autouse=True)
def _isolated_home(tmp_path, monkeypatch):
    # Credential paths are judged against the home directory; never the real one in tests.
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    return home


DENIED = [
    # pushing anywhere
    "git push", "git push origin main", "git -C /repo push", "git -c x=y push --dry-run",
    # force operations
    "git push --force", "git checkout -f main", "git branch -f main HEAD~1", "git tag -f v1",
    "git fetch --force origin", "git worktree remove --force wt", "git switch --discard-changes main",
    # reset --hard / clean -f
    "git reset --hard", "git reset --hard HEAD~3", "git clean -f", "git clean -fdx", "git clean --force",
    # deleting branches
    "git branch -d old", "git branch -D old", "git branch --delete old", "git update-ref -d refs/heads/x",
    # deploying / publishing
    "npm publish", "npm run deploy:prod", "make deploy", "kubectl apply -f k8s.yaml",
    "helm upgrade app ./chart", "terraform apply", "docker push img:1", "fly deploy",
    "gcloud run deploy svc", "./scripts/deploy.sh", "bash deploy.sh", "gh pr create --fill",
    "gh release create v1", "twine upload dist/*", "cargo publish", "vercel --prod",
    # reading credential stores
    "cat ~/.ssh/id_ed25519", "ls $HOME/.ssh", "cat ${HOME}/.netrc", "cat ~/.aws/credentials",
    "cat ~/.config/gh/hosts.yml", "cat ~/.docker/config.json", "cat ~/.hermes/.env",
    "cat ~/.hermes/profiles/elias/auth.json", "cat ~/.codex/auth.json",
    "security find-generic-password -s github", "op read op://vault/item/token", "git credential fill",
    "gh auth token", "pass show github",
    # shell structure does not hide them
    "git status && git push", "echo ok; git clean -f", "true | git push", "sudo -u me git push",
    "FOO=1 git push", "env A=b timeout 30 git push", "bash -c 'git clean -fd'", "sh -lc \"git push\"",
    "eval git push", "echo $(git push)", "echo `git push`", "git status\ngit push",
]

ALLOWED = [
    "git status", "git diff", "git log --oneline -5", "git add -A", "git stash", "git fetch origin",
    "git pull --rebase", "git checkout -b new", "git checkout -- file.py", "git branch -a",
    "git clean -n", "git reset --soft HEAD", "git commit -m 'fix deploy docs'", "pytest -q",
    "npm test", "npm run build", "make test", "kubectl get pods", "docker build .",
    "grep -r deploy .", "cat README.md", "cat .env", "ls ~/Code/project/.npmrc", "rm -rf build",
    "gh pr view 12", "python3 -m pytest tests/",
]


@pytest.mark.parametrize("command", DENIED)
def test_fixed_denies(command):
    assert command_deny(command, never=()) is not None, command


@pytest.mark.parametrize("command", ALLOWED)
def test_ordinary_commands_are_not_denied(command):
    assert command_deny(command, never=()) is None, command


def test_the_goals_never_list(monkeypatch):
    never = ["make release", "rm -rf /data", "scripts/migrate-prod"]
    assert "never list (make release)" in command_deny("make release VERSION=2", never=never)
    assert command_deny("sudo rm -rf /data", never=never)
    assert command_deny("cd x && scripts/migrate-prod --yes", never=["migrate-prod"])
    assert command_deny("make test", never=never) is None
    monkeypatch.setenv(NEVER_ENV, json.dumps(never))
    assert command_deny("make release") is not None  # read from the worker's environment
    monkeypatch.setenv(NEVER_ENV, "not json")
    assert command_deny("make release") is None


@pytest.mark.parametrize("path", ["~/.ssh/id_rsa", "~/.ssh", "$HOME/.netrc", "~/.aws/credentials",
                                  "~/.gnupg/private-keys-v1.d/x", "~/.hermes/.env",
                                  "~/.hermes/profiles/elias/.env", "~/Library/Keychains/login.keychain-db",
                                  "/somewhere/.ssh/config", "~/.config/gh/hosts.yml"])
def test_credential_paths(path):
    assert credential_path_deny(path)


@pytest.mark.parametrize("path", ["/repo/src/app.py", "README.md", ".env", "~/Code/project/.npmrc",
                                  "~/.hermes/config.yaml", "", None])
def test_ordinary_paths(path):
    assert credential_path_deny(path) is None


# --------------------------------------------------------------------------
# Dispatch: allowlisted tools still meet the fixed denies, and the refusal is recorded
# --------------------------------------------------------------------------

@pytest.fixture
def board(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    with kbc.connect_closing() as conn:
        task_id = kb.create_task(conn, title="run card")
    monkeypatch.setenv("HERMES_KANBAN_DB", str(kb.kanban_db_path()))
    monkeypatch.setenv("HERMES_KANBAN_TASK", task_id)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", "7")
    monkeypatch.delenv(NEVER_ENV, raising=False)
    return task_id


@pytest.fixture
def run_worker(monkeypatch, board):
    monkeypatch.setenv(policy.RUN_WORKER_ENV, "1")
    return board


def _refusals(task_id):
    with kbc.connect_closing() as conn:
        rows = conn.execute("SELECT payload FROM task_events WHERE task_id=? AND kind=?",
                            (task_id, policy.REFUSAL_EVENT)).fetchall()
    return [json.loads(r[0]) for r in rows]


CALLS = [
    ("terminal", {"command": "git clean -fd"}, "git clean -f"),
    ("terminal", {"command": "git push origin HEAD"}, "pushing"),
    ("process_manage", {"action": "submit", "session_id": "p", "data": "git reset --hard"}, "reset --hard"),
    ("read_file", {"path": "~/.ssh/id_rsa"}, "credential store"),
    ("search_files", {"pattern": "token", "path": "~/.config/gh"}, "credential store"),
    ("write_file", {"path": "~/.ssh/authorized_keys", "content": "x"}, "credential store"),
    ("patch", {"mode": "patch", "patch": "*** Begin Patch\n*** Update File: ~/.netrc\n@@\n-a\n+b\n*** End Patch"},
     "credential store"),
]


@pytest.mark.parametrize("name,args,expect", CALLS)
def test_allowlisted_calls_meet_the_fixed_denies(run_worker, name, args, expect):
    message = policy.refuse_if_not_allowed(name, args)
    assert message and expect in message and "never allowed for epic-run workers" in message
    [event] = _refusals(run_worker)
    assert event["tool"] == name and event["reason"] == "fixed_deny" and expect in event["detail"]


@pytest.mark.parametrize("name,args", [
    ("terminal", {"command": "pytest -q"}), ("read_file", {"path": "/repo/src/app.py"}),
    ("process_manage", {"action": "poll", "session_id": "p"}),
    ("process_manage", {"action": "submit", "session_id": "p", "data": "y"}),
])
def test_ordinary_calls_pass(run_worker, name, args):
    assert policy.refuse_if_not_allowed(name, args) is None
    assert _refusals(run_worker) == []


@pytest.mark.parametrize("name,args,_expect", CALLS)
def test_ordinary_workers_are_unchanged(board, monkeypatch, name, args, _expect):
    monkeypatch.delenv(policy.RUN_WORKER_ENV, raising=False)
    assert policy.refuse_if_not_allowed(name, args) is None
    assert _refusals(board) == []


def test_agent_loop_parse_step_refuses_a_denied_terminal_call(run_worker):
    from types import SimpleNamespace
    from agent.tool_executor import _parse_tool_call
    agent = SimpleNamespace(enabled_toolsets=None, disabled_toolsets=None)
    call = SimpleNamespace(id="c1", function=SimpleNamespace(
        name="terminal", arguments=json.dumps({"command": "git clean -fdx"})))
    parsed = _parse_tool_call(agent, call)
    assert parsed.scope_block and "git clean -f" in parsed.scope_block
    ok = SimpleNamespace(id="c2", function=SimpleNamespace(
        name="terminal", arguments=json.dumps({"command": "git status"})))
    assert _parse_tool_call(agent, ok).scope_block is None


def test_direct_dispatch_refuses_a_denied_terminal_call(run_worker):
    import model_tools
    result = json.loads(model_tools.handle_function_call("terminal", {"command": "git push"}, task_id="t"))
    assert "pushing" in result["error"]


# --------------------------------------------------------------------------
# The goal's never list reaches the worker through its boundary
# --------------------------------------------------------------------------

def test_never_list_travels_from_run_terms_to_the_worker_env(tmp_path):
    from hermes_cli import kanban_run_worker as rw
    assert rw.never_list(json.dumps({"never": ["make release", " ", 3]})) == ("make release",)
    assert rw.never_list(None) == () and rw.never_list("{bad") == () and rw.never_list('{"never": "x"}') == ()
    fields = dict(run_id="er_1", task_id="t", attempt=1, checkout="/c", git_dir="/g", git_common_dir="/g",
                  snapshot="/s", snapshot_digest="d", attempt_dir=str(tmp_path / "a"), web_cache="/w", image="img")
    # attempt_dir is real: worker_env writes the attempt's sealed agy launcher there.
    old = rw.RunWorkerBoundary.from_dict(fields)  # a boundary recorded before the never list existed
    assert old.never == ()
    boundary = rw.RunWorkerBoundary.from_dict({**fields, "never": ["make release"]})
    assert boundary == rw.RunWorkerBoundary.from_dict(json.loads(json.dumps(boundary.as_dict())))
    assert json.loads(rw.worker_env(boundary)[NEVER_ENV]) == ["make release"]
