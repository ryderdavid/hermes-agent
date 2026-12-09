"""Every scoped session, project chats included, has a scratch it may use (hermes-agent-1hi).

Regression: a project chat was told "Scratch directory: ~/.hermes/cache/scratch", had no session
scratch of its own, and every temporary write was hard-denied as Hermes state, so the agent fell
back to writing into the repository. These tests drive the real tool dispatcher and the real
macOS sandbox the way a gateway project session does.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent.session_scope import (
    SessionScope,
    canonical_path,
    clear_session_scope,
    get_session_scope,
    register_session_scope,
    session_scratch_path,
)
from agent.session_scope_confinement import wrap_local_command_for_scope
from model_tools import handle_function_call


@pytest.fixture(autouse=True)
def _isolated_user_home(tmp_path, monkeypatch):
    user_home = tmp_path / "user-home"
    user_home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(user_home))
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)


def _project_session(tmp_path: Path, monkeypatch, session_id: str = "20261209_114400_test01"):
    home = tmp_path / ".hermes"
    (home / "cache" / "scratch").mkdir(parents=True)
    monkeypatch.setenv("HERMES_HOME", str(home))
    repo = tmp_path / "Code" / "hermes-compose"
    repo.mkdir(parents=True)
    (repo / "README.md").write_text("# compose\n", encoding="utf-8")
    from hermes_cli import projects_db as pdb

    with pdb.connect_closing(home / "projects.db") as conn:
        pid = pdb.create_project(conn, name="hermes-compose", folders=[str(repo)], primary_path=str(repo))
    scope = register_session_scope(
        SessionScope(
            session_id=session_id,
            mode="project",
            project_id=pid,
            project_name="hermes-compose",
            allowed_roots=(canonical_path(repo),),
            revision=1,
            profile_home=str(home),
        ),
        task_id="task-" + session_id,
    )
    assert scope.scratch_dir is None  # project sessions start without one, as they do live
    return home, repo, scope


def test_project_session_writes_into_the_scratch_its_prompt_names(tmp_path, monkeypatch):
    home, repo, scope = _project_session(tmp_path, monkeypatch)
    sid, tid = scope.session_id, "task-" + scope.session_id
    try:
        named = session_scratch_path(scope)
        assert canonical_path(home) in named and "cache" not in named
        target = Path(named) / "mockboard" / "gen.py"
        res = handle_function_call(
            "write_file", {"path": str(target), "content": "print('mock')\n"}, task_id=tid, session_id=sid
        )
        assert "scope_error" not in res, res
        assert target.read_text(encoding="utf-8") == "print('mock')\n"
        assert oct(Path(named).stat().st_mode & 0o777) == "0o700"
        assert get_session_scope(sid).scratch_dir == named  # recorded on the live scope

        found = handle_function_call(
            "search_files", {"pattern": "mock", "path": named}, task_id=tid, session_id=sid
        )
        assert "scope_forbidden" not in found and "gen.py" in found
        assert not list(repo.rglob("gen.py"))  # nothing leaked into the project
    finally:
        clear_session_scope(sid)


def test_write_under_hermes_state_is_refused_and_names_the_session_scratch(tmp_path, monkeypatch):
    home, _repo, scope = _project_session(tmp_path, monkeypatch, "20261209_114400_test02")
    sid, tid = scope.session_id, "task-" + scope.session_id
    try:
        res = handle_function_call(
            "write_file",
            {"path": str(home / "cache" / "scratch" / "mockboard" / "gen.py"), "content": "x\n"},
            task_id=tid,
            session_id=sid,
        )
        parsed = json.loads(res)
        assert parsed["scope_error"] == "scope_forbidden"
        scratch = session_scratch_path(get_session_scope(sid))
        assert scratch in parsed["error"] and parsed["scratch_dir"] == scratch
        assert not (home / "cache" / "scratch" / "mockboard").exists()
    finally:
        clear_session_scope(sid)


def test_prompt_names_session_scratch_only_for_scoped_sessions(tmp_path, monkeypatch):
    from agent.prompt_builder import _local_host_hints
    from agent.system_prompt import _session_scratch_for_prompt

    _home, _repo, scope = _project_session(tmp_path, monkeypatch, "20261209_114400_test03")
    try:
        scratch = _session_scratch_for_prompt(SimpleNamespace(session_id=scope.session_id))
        assert scratch == session_scratch_path(scope)
        line = next(l for l in _local_host_hints(scratch)[0].splitlines() if l.startswith("Scratch directory:"))
        assert scratch in line and "never under ~/.hermes" in line and "cache/scratch" not in line
        assert _session_scratch_for_prompt(SimpleNamespace(session_id="20261209_000000_unscoped")) is None
        legacy = next(l for l in _local_host_hints()[0].splitlines() if l.startswith("Scratch directory:"))
        assert "cache" in legacy  # plain CLI runs keep Hermes' own scratch
    finally:
        clear_session_scope(scope.session_id)


def test_confined_shell_temp_vars_point_at_session_scratch(tmp_path, monkeypatch):
    _home, _repo, scope = _project_session(tmp_path, monkeypatch, "20261209_114400_test04")
    try:
        from agent.session_scope import ensure_session_scratch

        scope, scratch = ensure_session_scratch(scope)
        argv, _ = wrap_local_command_for_scope("true", scope)
        flat = " ".join(argv)
        for var in ("TMPDIR", "TMP", "TEMP", "HERMES_SCRATCH_DIR"):
            assert f"{var}={canonical_path(scratch)}" in flat
    finally:
        clear_session_scope(scope.session_id)


@pytest.mark.platforms("macos")
def test_real_sandbox_project_session_uses_scratch_for_temp_files(tmp_path, monkeypatch):
    """End to end under Seatbelt: the terminal tool of a project session (mktemp via $TMPDIR, Python
    tempfile, a write to the named scratch) works, and Hermes' own cache/scratch stays closed."""
    home, repo, scope = _project_session(tmp_path, monkeypatch, "20261209_114400_test05")
    sid, tid = scope.session_id, "task-" + scope.session_id
    # A live agent exports its session id (agent_init); the local terminal finds the scope by it.
    monkeypatch.setenv("HERMES_SESSION_ID", sid)
    try:
        named = session_scratch_path(scope)
        res = handle_function_call(
            "terminal",
            {
                "command": (
                    f'cd {canonical_path(repo)} && f=$(mktemp "$TMPDIR/mk.XXXXXX") && echo TMP_OK > "$f" && echo "MK=$f" && '
                    f'g=$(mktemp) && echo SYS_TMP_OK > "$g" && cat "$g" && '
                    f'python3 -c "import tempfile;print(\'PY=\'+tempfile.gettempdir())" && '
                    f'mkdir -p {named}/notes && echo NOTE > {named}/notes/a.txt && cat {named}/notes/a.txt && '
                    f'(echo bad > {canonical_path(home)}/cache/scratch/leak.txt) 2>&1 || echo HERMES_DENIED'
                )
            },
            task_id=tid,
            session_id=sid,
        )
        out = json.loads(res).get("output", res)
        assert f"MK={named}/mk." in out, out
        assert "SYS_TMP_OK" in out, out  # macOS mktemp's own per-user temp dir stays usable
        assert f"PY={named}" in out, out
        assert "NOTE" in out and "HERMES_DENIED" in out, out
        assert not (home / "cache" / "scratch" / "leak.txt").exists()
    finally:
        clear_session_scope(sid)


# --- Gotchas found by replaying real refused tool calls from live project chats (hermes-agent-1hi) ---


def _installed_skill(home: Path) -> Path:
    skill = home / "skills" / "dev" / "demo-skill"
    (skill / "scripts").mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: demo-skill\n---\nRun scripts/hello.sh\n", encoding="utf-8")
    script = skill / "scripts" / "hello.sh"
    script.write_text("#!/bin/sh\necho SKILL_SCRIPT_RAN\n", encoding="utf-8")
    script.chmod(0o755)
    return skill


def test_installed_skills_are_readable_but_not_writable(tmp_path, monkeypatch):
    home, _repo, scope = _project_session(tmp_path, monkeypatch, "20261209_114400_test06")
    sid, tid = scope.session_id, "task-" + scope.session_id
    skill = _installed_skill(home)
    (home / ".env").write_text("SECRET=1\n", encoding="utf-8")
    try:
        read = handle_function_call("read_file", {"path": str(skill / "SKILL.md")}, task_id=tid, session_id=sid)
        assert "scope_error" not in read and "demo-skill" in read, read
        found = handle_function_call(
            "search_files", {"pattern": "SKILL_SCRIPT", "path": str(home / "skills")}, task_id=tid, session_id=sid
        )
        assert "scope_error" not in found and "hello.sh" in found, found
        wrote = handle_function_call(
            "write_file", {"path": str(skill / "SKILL.md"), "content": "x\n"}, task_id=tid, session_id=sid
        )
        assert json.loads(wrote)["scope_error"] == "scope_forbidden"
        secret = handle_function_call("read_file", {"path": str(home / ".env")}, task_id=tid, session_id=sid)
        assert json.loads(secret)["scope_error"] == "scope_forbidden"  # the rest of HERMES_HOME stays closed
    finally:
        clear_session_scope(sid)


def test_toolchain_env_gives_android_its_own_home_and_a_visible_java(tmp_path, monkeypatch):
    from agent import session_scope_toolchains as tc

    home, _repo, scope = _project_session(tmp_path, monkeypatch, "20261209_114400_test07")
    jdk = tmp_path / "jdk"
    (jdk / "bin").mkdir(parents=True)
    (jdk / "bin" / "java").write_text("#!/bin/sh\n", encoding="utf-8")
    monkeypatch.setattr(tc, "JAVA_HOME_CANDIDATES", (str(jdk),))
    monkeypatch.setenv("JAVA_HOME", str(tmp_path / "user-home" / ".sdkman" / "java"))  # hidden in the sandbox
    (home / "tools").mkdir()
    try:
        access = tc.resolve_toolchain_access(
            scope, home_real=canonical_path(tmp_path / "user-home"), hermes_real=canonical_path(home)
        )
        env = dict(access.env)
        assert env["ANDROID_USER_HOME"].startswith(access.cache_dir)
        assert env["JAVA_HOME"] == str(jdk)
        assert canonical_path(home / "tools") in access.hermes_read_only
        assert canonical_path(home) not in access.hermes_read_only
    finally:
        clear_session_scope(scope.session_id)


@pytest.mark.platforms("macos")
def test_real_sandbox_skills_tools_and_hidden_cwd(tmp_path, monkeypatch):
    """Under Seatbelt: a skill's script runs, a Hermes-managed tool on PATH runs, skills stay
    read-only, and after a cd into hidden Hermes state the next command starts in the project."""
    home, repo, scope = _project_session(tmp_path, monkeypatch, "20261209_114400_test08")
    sid, tid = scope.session_id, "task-" + scope.session_id
    monkeypatch.setenv("HERMES_SESSION_ID", sid)
    monkeypatch.setenv("TERMINAL_CWD", str(repo))
    skill = _installed_skill(home)
    tool_bin = home / "tools" / "demo-1.0" / "bin"
    tool_bin.mkdir(parents=True)
    (tool_bin / "hermes-demo-tool").write_text("#!/bin/sh\necho MANAGED_TOOL_RAN\n", encoding="utf-8")
    (tool_bin / "hermes-demo-tool").chmod(0o755)
    (home / "hermes-agent").mkdir()

    def run(cmd: str) -> str:
        res = handle_function_call("terminal", {"command": cmd}, task_id=tid, session_id=sid)
        return json.loads(res).get("output", res)

    try:
        out = run(
            f"sh {canonical_path(skill)}/scripts/hello.sh; {canonical_path(tool_bin)}/hermes-demo-tool; "
            f"(echo x > {canonical_path(skill)}/SKILL.md) 2>&1 || echo SKILL_WRITE_DENIED"
        )
        assert "SKILL_SCRIPT_RAN" in out and "MANAGED_TOOL_RAN" in out and "SKILL_WRITE_DENIED" in out, out
        assert "demo-skill" in (skill / "SKILL.md").read_text(encoding="utf-8")
        run(f"cd {canonical_path(home)}/hermes-agent")
        after = run("pwd")
        assert "getcwd" not in after and canonical_path(repo) in after, after
    finally:
        clear_session_scope(sid)
