"""Worktree guard hook (OpenSpec in-repo-worktrees, agent shell commands): shell `git worktree
add|move` may only target <repo>/.worktrees/<name>, for Claude Code and Hermes hook payloads."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from hermes_cli.worktree_guard import check, main, run_hook

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git required")
REPO_ROOT = Path(__file__).resolve().parents[2]


def _git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "Code" / "proj"
    root.mkdir(parents=True)
    _git(root, "init", "-q", "-b", "main")
    _git(root, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "init")
    return root.resolve()


def _bash(command, cwd):
    return json.dumps({"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(cwd)})


def test_in_repo_worktree_is_allowed(repo):
    assert run_hook(_bash("git worktree add .worktrees/feat -b feat", repo)) == (0, "")
    assert check(f"git worktree add {repo}/.worktrees/feat", repo) is None


def test_sibling_is_blocked_and_the_fix_comes_first(repo):
    code, msg = run_hook(_bash("git worktree add ../proj-feat -b feat", repo))
    assert code == 2
    assert msg.startswith(f"Use: git worktree add {repo}/.worktrees/<name> -b <branch>")
    assert len(msg) <= 400 or msg[:400].startswith("Use: git worktree add")


def test_the_old_shared_worktree_home_is_blocked(repo):
    code, msg = run_hook(_bash("git worktree add ~/Code/.worktrees/proj/feat -b feat", repo))
    assert code == 2 and f"{repo}/.worktrees/<name>" in msg


def test_from_inside_a_tree_the_allowed_place_is_beside_it(repo, capsys):
    inner = repo / ".worktrees" / "a"
    _git(repo, "worktree", "add", "-q", str(inner), "-b", "a")
    assert check("git worktree add ../b -b b", inner) is None          # <repo>/.worktrees/b
    assert check("git worktree add .worktrees/b -b b", inner) is not None  # would nest
    assert main(["--path", str(inner), "b"]) == 0
    assert capsys.readouterr().out.strip() == str(repo / ".worktrees" / "b")


def test_hermes_terminal_payload_takes_its_folder_from_workdir_then_terminal_cwd(repo, tmp_path):
    elsewhere = tmp_path / "not-a-repo"
    elsewhere.mkdir()
    payload = {"tool_name": "terminal", "tool_input": {"command": "git worktree add ../x"},
               "extra": {"terminal_cwd": str(elsewhere)}, "cwd": str(elsewhere)}
    payload["tool_input"]["workdir"] = str(repo)
    assert run_hook(json.dumps(payload))[0] == 2
    del payload["tool_input"]["workdir"]
    payload["extra"]["terminal_cwd"] = str(repo)
    assert run_hook(json.dumps(payload))[0] == 2
    payload["extra"]["terminal_cwd"] = str(elsewhere)
    assert run_hook(json.dumps(payload))[0] == 0  # falls to cwd: not a repo


def test_a_non_repo_folder_and_other_tools_pass(tmp_path, repo):
    assert run_hook(_bash("git worktree add ../x", tmp_path)) == (0, "")
    assert run_hook(json.dumps({"tool_name": "Read", "tool_input": {"command": "git worktree add ../x"},
                                "cwd": str(repo)})) == (0, "")
    assert run_hook("not json") == (0, "")


def test_dash_c_leading_cd_move_and_unexpanded_targets(repo, tmp_path):
    other = tmp_path / "x"
    other.mkdir()
    assert check(f"git -C {repo} worktree add {repo}/../stray", other) is not None
    assert check(f"git -C {repo} worktree add .worktrees/ok -b ok", other) is None
    assert check(f"cd {repo} && git worktree add .worktrees/ok", other) is None
    assert check(f"cd {repo} && git worktree add ../stray", other) is not None
    assert check("git worktree move .worktrees/a ../elsewhere", repo) is not None
    assert check("git worktree move .worktrees/a .worktrees/b", repo) is None
    assert "literal path" in check('git worktree add "$HOME/x"', repo)
    assert "literal path" in check("git worktree add `pwd`/x", repo)


def test_unrelated_commands_pass(repo):
    for cmd in ("git status", "git worktree list", "echo worktree add", "git worktree remove .worktrees/a"):
        assert check(cmd, repo) is None


def test_runs_as_a_module_with_the_hook_exit_code(repo):
    """The fast hook path, `python -m hermes_cli.worktree_guard`, blocks with exit 2."""
    r = subprocess.run([sys.executable, "-m", "hermes_cli.worktree_guard"], cwd=REPO_ROOT,
                       input=_bash("git worktree add ../stray", repo), capture_output=True, text=True,
                       env={**os.environ, "PYTHONPATH": str(REPO_ROOT)}, check=False)
    assert r.returncode == 2 and r.stderr.startswith("Use: git worktree add")


# ── built into the terminal tool (Ryder: "make it part of its standard install") ─────────────


def _pre_exec(command, repo):
    import tools.terminal_tool as tt
    try:
        tt._pre_exec_block(command, env=None, env_type="local", cwd=str(repo), workdir=str(repo),
                           session_key="worktree-guard-test")
    except tt._Rejected as rejected:
        return json.loads(rejected.args[0] if rejected.args else str(rejected))
    return None


def test_terminal_tool_refuses_a_stray_worktree_and_allows_an_in_repo_one(repo):
    refused = _pre_exec("git worktree add ../x -b x", repo)
    assert refused is not None and refused["status"] == "blocked" and refused["exit_code"] == 1
    assert refused["error"].startswith(f"Use: git worktree add {repo}/.worktrees/<name>")
    assert _pre_exec("git worktree add .worktrees/x -b x", repo) is None
    assert _pre_exec("git status", repo) is None


def test_the_config_switch_turns_the_terminal_check_off(repo):
    from hermes_constants import get_hermes_home
    (get_hermes_home() / "config.yaml").write_text("worktrees:\n  guard_shell_commands: false\n")
    assert _pre_exec("git worktree add ../x -b x", repo) is None
    (get_hermes_home() / "config.yaml").write_text("worktrees:\n  guard_shell_commands: true\n")
    assert _pre_exec("git worktree add ../x -b x", repo) is not None


def test_the_switch_is_on_by_default():
    from hermes_cli.config_defaults import DEFAULT_CONFIG
    assert DEFAULT_CONFIG["worktrees"]["guard_shell_commands"] is True
