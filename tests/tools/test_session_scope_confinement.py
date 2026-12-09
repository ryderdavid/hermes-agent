"""Tool, execution-backend, worker confinement and owner consent tests (wem, 9oa)."""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from pathlib import Path

import pytest

from agent.session_scope import (
    SessionScope,
    canonical_path,
    clear_session_scope,
    inherit_child_scope,
    register_session_scope,
    validate_worktree_placement,
)
from agent.session_scope_confinement import (
    ScopeConsentManager,
    ScopeUnconfinedBackendError,
    get_scope_consent_manager,
    inventory_execution_backends,
    verify_backend_confinement,
    wrap_local_command_for_scope,
)
from model_tools import handle_function_call
from tools.project_tools import project_list, project_switch


@pytest.fixture(autouse=True)
def _isolated_user_home(tmp_path, monkeypatch):
    # Confined commands create a per-project tool cache under the user's cache dir; keep it in tmp.
    user_home = tmp_path / "user-home"
    user_home.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(user_home))
    monkeypatch.delenv("XDG_CACHE_HOME", raising=False)


def _setup_two_fixture_repos(tmp_path: Path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    (home / "secret.env").write_text("TOP_SECRET_TOKEN=xyz\n", encoding="utf-8")

    voicebar = tmp_path / "Code" / "VoiceBar"
    material = tmp_path / "Code" / "HermesMaterial"
    voicebar.mkdir(parents=True)
    material.mkdir(parents=True)
    (voicebar / "app.dart").write_text("// voicebar source\n", encoding="utf-8")
    (material / "foreign_secret_file.dart").write_text("FOREIGN_SECRET_CONTENT_999\n", encoding="utf-8")

    from hermes_cli import projects_db as pdb

    with pdb.connect_closing(home / "projects.db") as conn:
        p_vb = pdb.create_project(conn, name="VoiceBar", folders=[str(voicebar)], primary_path=str(voicebar))
        p_hm = pdb.create_project(conn, name="Hermes Material", folders=[str(material)], primary_path=str(material))
    return home, voicebar, material, p_vb, p_hm


def test_broker_in_project_allowed_foreign_and_symlink_and_hermes_denied_zero_leak(tmp_path, monkeypatch):
    home, voicebar, material, p_vb, p_hm = _setup_two_fixture_repos(tmp_path, monkeypatch)
    scope = register_session_scope(
        SessionScope(
            session_id="sess-vb",
            mode="project",
            project_id=p_vb,
            project_name="VoiceBar",
            allowed_roots=(canonical_path(voicebar),),
            revision=1,
            profile_home=str(home),
        ),
        task_id="task-vb",
    )
    mgr = get_scope_consent_manager()
    seen_requests = []

    def deny_emitter(req):
        seen_requests.append(req.to_wire())
        return {"decision": "deny", "revision": req.revision}

    mgr.set_emitter(deny_emitter)
    try:
        # 1. In-project read succeeds.
        ok_res = handle_function_call(
            "read_file", {"path": str(voicebar / "app.dart")}, task_id="task-vb", session_id="sess-vb"
        )
        assert "voicebar source" in ok_res

        # 2. Foreign repo read pauses for owner consent; denial leaks ZERO foreign filenames or content.
        denied_res = handle_function_call(
            "read_file",
            {"path": str(material / "foreign_secret_file.dart")},
            task_id="task-vb",
            session_id="sess-vb",
        )
        parsed = json.loads(denied_res)
        assert parsed["success"] is False
        assert parsed["scope_error"] == "scope_denied"
        assert "foreign_secret_file.dart" not in denied_res
        assert "FOREIGN_SECRET_CONTENT_999" not in denied_res
        assert len(seen_requests) == 1
        assert seen_requests[0]["actor"] == "parent"
        assert seen_requests[0]["destination"]["project_id"] == p_hm

        # 3. Symlink inside VoiceBar pointing to foreign repo is caught by canonical realpath at use!
        evil_link = voicebar / "escape.dart"
        os.symlink(material / "foreign_secret_file.dart", evil_link)
        link_res = handle_function_call(
            "read_file", {"path": str(evil_link)}, task_id="task-vb", session_id="sess-vb"
        )
        assert json.loads(link_res)["scope_error"] == "scope_denied"
        assert "FOREIGN_SECRET_CONTENT_999" not in link_res

        # 4. Hermes profile internal state (~/.hermes) is hard-blocked without even prompting.
        before_prompts = len(seen_requests)
        hermes_res = handle_function_call(
            "read_file", {"path": str(home / "secret.env")}, task_id="task-vb", session_id="sess-vb"
        )
        assert json.loads(hermes_res)["scope_error"] == "scope_forbidden"
        assert "TOP_SECRET_TOKEN" not in hermes_res
        assert len(seen_requests) == before_prompts

        # 5. Worktree placement outside owning repository is rejected; inside .worktrees is allowed.
        assert validate_worktree_placement(scope, voicebar / ".worktrees" / "feat-a") is None
        assert validate_worktree_placement(scope, tmp_path / "Code" / "VoiceBar-sibling") is not None
    finally:
        mgr.set_emitter(None)
        clear_session_scope("sess-vb")


def test_parent_and_delegated_child_wait_for_owner_consent_and_allow_once_is_single_use(tmp_path, monkeypatch):
    home, voicebar, material, p_vb, p_hm = _setup_two_fixture_repos(tmp_path, monkeypatch)
    parent_scope = register_session_scope(
        SessionScope(
            session_id="sess-fanout",
            mode="project",
            project_id=p_vb,
            project_name="VoiceBar",
            allowed_roots=(canonical_path(voicebar),),
            revision=1,
            profile_home=str(home),
        ),
        task_id="task-parent",
    )
    child_scope = inherit_child_scope(
        parent_scope,
        child_task_id="task-worker-1",
        subagent_id="worker-1",
        subagent_goal="Audit /Code/HermesMaterial",
    )
    mgr = get_scope_consent_manager()
    decisions_queue = ["deny", "allow_once", "deny"]
    captured = []

    def emitter(req):
        captured.append(req.to_wire())
        return {"decision": decisions_queue.pop(0), "revision": req.revision}

    mgr.set_emitter(emitter)
    try:
        foreign_file = str(material / "foreign_secret_file.dart")

        # Delegated worker denied -> zero foreign content/filename.
        child_deny = handle_function_call(
            "read_file", {"path": foreign_file}, task_id="task-worker-1", session_id="sess-fanout"
        )
        assert json.loads(child_deny)["scope_error"] == "scope_denied"
        assert "FOREIGN_SECRET_CONTENT_999" not in child_deny
        assert captured[0]["actor"] == "subagent"
        assert captured[0]["subagent_id"] == "worker-1"
        assert captured[0]["destination"]["project_id"] == p_hm

        # Allow once covers EXACTLY one operation; second read must ask again and is denied!
        child_once = handle_function_call(
            "read_file", {"path": foreign_file}, task_id="task-worker-1", session_id="sess-fanout"
        )
        assert "FOREIGN_SECRET_CONTENT_999" in child_once

        child_second = handle_function_call(
            "read_file", {"path": foreign_file}, task_id="task-worker-1", session_id="sess-fanout"
        )
        assert json.loads(child_second)["scope_error"] == "scope_denied"
        assert len(captured) == 3

        # Revision bump fences stale child immediately without even prompting!
        register_session_scope(
            SessionScope(
                session_id="sess-fanout",
                mode="project",
                project_id=p_hm,
                project_name="Hermes Material",
                allowed_roots=(canonical_path(material),),
                revision=2,
                profile_home=str(home),
            ),
            task_id="task-parent",
        )
        fenced = handle_function_call(
            "read_file", {"path": str(voicebar / "app.dart")}, task_id="task-worker-1", session_id="sess-fanout"
        )
        assert json.loads(fenced)["scope_error"] == "scope_revision_stale"
        assert child_scope.revision == 1
    finally:
        mgr.set_emitter(None)
        clear_session_scope("sess-fanout")


def test_desktop_project_tool_requires_owner_consent_even_under_yolo(tmp_path, monkeypatch):
    home, voicebar, _material, p_vb, _p_hm = _setup_two_fixture_repos(tmp_path, monkeypatch)
    monkeypatch.setenv("HERMES_YOLO_MODE", "1")
    register_session_scope(
        SessionScope(
            session_id="sess-yolo",
            mode="project",
            project_id=p_vb,
            project_name="VoiceBar",
            allowed_roots=(canonical_path(voicebar),),
            revision=1,
            profile_home=str(home),
        ),
        task_id="task-yolo",
    )
    mgr = get_scope_consent_manager()
    prompts = []
    mgr.set_emitter(lambda req: (prompts.append(req.to_wire()), {"decision": "deny", "revision": req.revision})[1])
    try:
        # project_list in scoped chat exposes ONLY the bound project, never foreign projects.
        listed = json.loads(project_list(task_id="task-yolo"))
        assert [p["id"] for p in listed["projects"]] == [p_vb]

        # project_switch cannot bypass owner consent even with YOLO enabled.
        switched = json.loads(project_switch("Hermes Material", task_id="task-yolo"))
        assert switched["success"] is False
        assert switched["scope_error"] == "scope_denied"
        assert len(prompts) == 1
        assert "allow_once" not in prompts[0]["allowed_decisions"]
    finally:
        mgr.set_emitter(None)
        clear_session_scope("sess-yolo")


def test_consent_manager_concurrent_responders_replay_and_auth_checks():
    mgr = ScopeConsentManager()
    scope = SessionScope(
        session_id="sess-conc",
        mode="project",
        project_id="p_vb",
        project_name="VoiceBar",
        allowed_roots=("/tmp/vb",),
        revision=3,
        profile_home="/tmp/home-a",
        owner_user_id="owner-1",
    )
    req = mgr.create_request(
        scope,
        operation="read_file",
        access_mode="read",
        target_path="/tmp/other/a.txt",
        destination_project_id="p_other",
        destination_project_name="Other",
        timeout_seconds=10.0,
    )

    # Wrong revision / owner / profile are rejected and leave request pending.
    with pytest.raises(Exception):
        mgr.respond(req.request_id, decision="allow_once", revision=2, owner_user_id="owner-1")
    with pytest.raises(Exception):
        mgr.respond(req.request_id, decision="allow_once", revision=3, owner_user_id="intruder")
    with pytest.raises(Exception):
        mgr.respond(req.request_id, decision="allow_once", revision=3, profile_home="/tmp/home-b")

    # First valid explicit response wins; concurrent/replayed second response returns existing outcome.
    first = mgr.respond(req.request_id, decision="allow_once", revision=3, owner_user_id="owner-1", profile_home="/tmp/home-a")
    second = mgr.respond(req.request_id, decision="deny", revision=3, owner_user_id="owner-1", profile_home="/tmp/home-a")
    assert first["decision"] == "allow_once" and first["replayed"] is False
    assert second["decision"] == "allow_once" and second["replayed"] is True


def test_unconfined_remote_backends_withheld():
    inv = inventory_execution_backends()
    for name in ("ssh", "modal", "daytona", "vercel_sandbox"):
        assert inv[name].confined is False
        with pytest.raises(ScopeUnconfinedBackendError):
            verify_backend_confinement(name)


@pytest.mark.platforms("macos")
def test_macos_seatbelt_real_execution_permits_project_and_blocks_foreign(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    (home / "config.yaml").write_text("secret: hermes-internal\n", encoding="utf-8")

    code_root = tmp_path / "Code"
    voicebar = code_root / "VoiceBar"
    foreign = code_root / "HermesMaterial"
    voicebar.mkdir(parents=True)
    foreign.mkdir(parents=True)
    (voicebar / "ok.txt").write_text("IN_SCOPE_OK\n", encoding="utf-8")
    (foreign / "secret.txt").write_text("FOREIGN_BLOCKED_DATA\n", encoding="utf-8")

    scope = SessionScope(
        session_id="sess-sb",
        mode="project",
        project_id="p_vb",
        project_name="VoiceBar",
        allowed_roots=(canonical_path(voicebar),),
        revision=1,
        profile_home=str(home),
    )

    # 1. Permitted in-project read succeeds under Seatbelt.
    argv_ok, mech = wrap_local_command_for_scope(
        f"cat {canonical_path(voicebar / 'ok.txt')}",
        scope,
        extra_denied_roots=(canonical_path(code_root),),
    )
    assert mech == "macos_seatbelt_sandbox_exec"
    res_ok = subprocess.run(argv_ok, capture_output=True, text=True, check=False)
    assert res_ok.returncode == 0
    assert "IN_SCOPE_OK" in res_ok.stdout

    # 2. Foreign repo read fails at kernel level under the same execution identity!
    argv_foreign, _ = wrap_local_command_for_scope(
        f"cat {canonical_path(foreign / 'secret.txt')}",
        scope,
        extra_denied_roots=(canonical_path(code_root),),
    )
    res_foreign = subprocess.run(argv_foreign, capture_output=True, text=True, check=False)
    assert res_foreign.returncode != 0
    assert "FOREIGN_BLOCKED_DATA" not in res_foreign.stdout
    assert "FOREIGN_BLOCKED_DATA" not in res_foreign.stderr

    # 3. Profile state (~/.hermes) read also blocked at kernel level!
    argv_hermes, _ = wrap_local_command_for_scope(
        f"cat {canonical_path(home / 'config.yaml')}",
        scope,
        extra_denied_roots=(canonical_path(code_root),),
    )
    res_hermes = subprocess.run(argv_hermes, capture_output=True, text=True, check=False)
    assert res_hermes.returncode != 0
    assert "hermes-internal" not in res_hermes.stdout


@pytest.mark.platforms("macos")
def test_macos_seatbelt_lets_git_and_dolt_read_identity_config_but_not_write_it(tmp_path, monkeypatch):
    # bd (embedded Dolt) refuses to open a board without ~/.dolt, and git exits on an unreadable
    # ~/.gitconfig, so a confined shell needs both readable; the rest of HOME stays denied.
    user_home = tmp_path / "home"
    (user_home / ".dolt").mkdir(parents=True)
    (user_home / ".dolt" / "config_global.json").write_text('{"user.name": "Dolt Person"}', encoding="utf-8")
    (user_home / ".gitconfig").write_text("[user]\n\tname = Git Person\n", encoding="utf-8")
    (user_home / ".ssh").mkdir()
    (user_home / ".ssh" / "id_test").write_text("PRIVATE_KEY_DATA\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(user_home))
    hermes = tmp_path / "hermes"
    hermes.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(hermes))
    project = user_home / "Code" / "proj"
    project.mkdir(parents=True)
    scope = SessionScope(
        session_id="sess-cfg", mode="project", project_id="p_proj", project_name="proj",
        allowed_roots=(canonical_path(project),), revision=1, profile_home=str(hermes),
    )

    def run(command: str) -> subprocess.CompletedProcess:
        argv, _ = wrap_local_command_for_scope(f"cd {canonical_path(project)} && {command}", scope)
        return subprocess.run(argv, capture_output=True, text=True, check=False, env={**os.environ, "HOME": str(user_home)})

    dolt = run(f"cat {canonical_path(user_home / '.dolt' / 'config_global.json')}")
    assert "Dolt Person" in dolt.stdout, dolt.stderr
    git = run("git config --global user.name")
    assert git.stdout.strip() == "Git Person", git.stderr

    write = run(f"echo x > {canonical_path(user_home / '.dolt' / 'planted')}")
    assert write.returncode != 0
    assert not (user_home / ".dolt" / "planted").exists()
    key = run(f"cat {canonical_path(user_home / '.ssh' / 'id_test')}")
    assert key.returncode != 0
    assert "PRIVATE_KEY_DATA" not in key.stdout
