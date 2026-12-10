"""A chat bound to a project stays in it and starts in its folder (hermes-agent-yqk)."""

from __future__ import annotations

from agent.session_scope import canonical_path
from hermes_state import SessionDB
from tui_gateway import project_tree as pt
from tui_gateway.session_workdir import _scoped_resume_cwd

import os
import tui_gateway.session_workdir as sw

# session_workdir's helpers run with server.py's globals; give the bare module the one it needs here.
sw.os = os


def _session(sid, cwd, **over):
    row = {"id": sid, "cwd": cwd, "git_branch": "", "git_repo_root": "", "started_at": 1000,
           "last_active": 1000, "title": "t", "preview": None, "source": "tui"}
    row.update(over)
    return row


def _project(pid, path):
    return {"id": pid, "name": pid, "primary_path": path, "archived": False,
            "folders": [{"path": path, "is_primary": True}]}


def _node(tree, pid):
    return next(p for p in tree["projects"] if p["id"] == pid)


def test_bound_chat_with_a_foreign_cwd_is_listed_in_its_project():
    projects = [_project("p_compose", "/Users/r/Code/hermes-compose")]
    sessions = [
        _session("bound", "/Users/r/.hermes", scope_project_id="p_compose"),
        _session("bound-no-cwd", None, scope_project_id="p_compose"),
        _session("by-folder", "/Users/r/Code/hermes-compose/app"),
        _session("elsewhere", "/Users/r/.hermes"),
    ]
    tree = pt.build_tree(projects, sessions, [], resolve=lambda _cwd: None, hydrate=True)
    ids = set(_node(tree, "p_compose")["sessionIds"])
    assert {"bound", "bound-no-cwd", "by-folder"} <= ids
    assert "elsewhere" not in ids
    assert _node(tree, "p_compose")["sessionCount"] == 3


def test_binding_to_an_unknown_or_archived_project_falls_back_to_folders():
    projects = [_project("p_a", "/w/a"), {**_project("p_old", "/w/old"), "archived": True}]
    sessions = [_session("s1", "/w/a/x", scope_project_id="p_old"),
                _session("s2", "/w/a/y", scope_project_id="p_missing")]
    tree = pt.build_tree(projects, sessions, [], resolve=lambda _cwd: None, hydrate=True)
    assert {"s1", "s2"} <= set(_node(tree, "p_a")["sessionIds"])


def _bound_db(tmp_path):
    db = SessionDB(db_path=tmp_path / "state.db")
    repo = tmp_path / "hermes-compose"
    (repo / "app").mkdir(parents=True)
    db.create_session("bound", source="tui")
    db.create_or_get_session_scope("bound", mode="project", project_id="p_compose", project_name="hermes-compose",
                                   allowed_roots=[str(repo)], creation_mode="project")
    db.create_session("free", source="tui")
    return db, repo


def test_project_scope_ids_lists_only_project_bindings(tmp_path):
    db, _repo = _bound_db(tmp_path)
    try:
        db.create_or_get_session_scope("quick", mode="unscoped", creation_mode="standard")
        assert db.project_scope_ids() == {"bound": "p_compose"}
    finally:
        db.close()


def test_resume_cwd_for_a_bound_chat(tmp_path):
    db, repo = _bound_db(tmp_path)
    root = canonical_path(repo)
    try:
        # Minted then reopened before its first prompt: no stored cwd -> the project's root.
        assert _scoped_resume_cwd(db, "bound", "") == root
        # Stored cwd outside the project (the Hermes home fallback) -> the project's root.
        assert _scoped_resume_cwd(db, "bound", str(tmp_path / ".hermes")) == root
        # A sibling folder that only shares a name prefix is outside too.
        assert _scoped_resume_cwd(db, "bound", str(tmp_path / "hermes-compose-old")) == root
        # Inside the project: kept.
        assert _scoped_resume_cwd(db, "bound", str(repo / "app")) == str(repo / "app")
        assert _scoped_resume_cwd(db, "bound", str(repo)) == str(repo)
        # Unbound chats keep whatever they had, including nothing.
        assert _scoped_resume_cwd(db, "free", "") == ""
        assert _scoped_resume_cwd(db, "free", "/tmp/x") == "/tmp/x"
        assert _scoped_resume_cwd(db, "unknown", "/tmp/y") == "/tmp/y"
    finally:
        db.close()


def test_bound_chats_outside_the_project_are_filed_under_its_primary_folder():
    projects = [_project("p_compose", "/w/compose")]
    sessions = [_session("foreign", "/Users/r/.hermes", scope_project_id="p_compose"),
                _session("empty", None, scope_project_id="p_compose")]
    tree = pt.build_tree(projects, sessions, [], resolve=lambda _cwd: None, hydrate=True)
    lanes = {r["path"]: [s["id"] for g in r["groups"] for s in g["sessions"]] for r in _node(tree, "p_compose")["repos"]}
    assert sorted(lanes.get("/w/compose", [])) == ["empty", "foreign"]
    assert "/Users/r/.hermes" not in lanes
