"""Epic-run worker tool allowlist, hosted-tool switch-off and per-attempt page cache (hermes-agent-dkt.13).

Spec: beads-epic-runner Decision 15; epic-run-workers requirement "Every route works
behind the same boundary" (scenarios "Tools outside the allowlist" and "Cached pages
stay with their attempt").
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from tools import run_worker_policy as policy

REFUSED = ("delegate_task", "execute_code", "browser_exec", "mcp_github_create_issue",
           "kanban_complete", "tool_call", "memory", "skill_manage")


@pytest.fixture
def board(tmp_path, monkeypatch):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    kb.init_db()
    with kbc.connect_closing() as conn:
        task_id = kb.create_task(conn, title="run card")
    monkeypatch.setenv("HERMES_KANBAN_DB", str(kb.kanban_db_path()))
    monkeypatch.setenv("HERMES_KANBAN_TASK", task_id)
    monkeypatch.setenv("HERMES_KANBAN_RUN_ID", "7")
    return task_id


@pytest.fixture
def run_worker(monkeypatch, board):
    monkeypatch.setenv(policy.RUN_WORKER_ENV, "1")
    policy._hosted_recorded.clear()
    return board


def _refusals(task_id):
    with kbc.connect_closing() as conn:
        rows = conn.execute("SELECT payload, run_id FROM task_events WHERE task_id=? AND kind=?",
                            (task_id, policy.REFUSAL_EVENT)).fetchall()
    return [(json.loads(r[0]), r[1]) for r in rows]


@pytest.mark.parametrize("name", REFUSED)
def test_tools_outside_the_allowlist_are_refused_and_recorded(run_worker, name):
    message = policy.refuse_if_not_allowed(name)
    assert message and name in message
    assert _refusals(run_worker) == [({"tool": name, "reason": "not_allowlisted"}, 7)]


@pytest.mark.parametrize("name", sorted(policy.ALLOWED_TOOLS))
def test_allowlisted_tools_pass(run_worker, name):
    assert policy.refuse_if_not_allowed(name) is None
    assert _refusals(run_worker) == []


def test_ordinary_workers_are_unchanged(board, monkeypatch):
    monkeypatch.delenv(policy.RUN_WORKER_ENV, raising=False)
    assert policy.refuse_if_not_allowed("delegate_task") is None
    assert policy.hosted_tools_allowed("provider_hosted_web_search")
    assert _refusals(board) == []


def _tool_call(name, args):
    return SimpleNamespace(id="call_1", function=SimpleNamespace(name=name, arguments=json.dumps(args)))


def test_agent_loop_blocks_before_dispatch(run_worker):
    from agent.tool_executor import _parse_tool_call
    agent = SimpleNamespace(enabled_toolsets=None, disabled_toolsets=None)
    blocked = _parse_tool_call(agent, _tool_call("delegate_task", {"goal": "x"}))
    assert blocked.scope_block and "delegate_task" in blocked.scope_block
    allowed = _parse_tool_call(agent, _tool_call("read_file", {"path": "/x"}))
    assert allowed.scope_block is None


def test_direct_dispatch_is_refused(run_worker):
    import model_tools
    result = json.loads(model_tools.handle_function_call("execute_code", {"code": "print(1)"}, task_id="t"))
    assert "not available to epic-run workers" in result["error"]
    assert _refusals(run_worker)[0][0]["tool"] == "execute_code"


def test_run_handoff_tool_exists_only_for_run_workers(board, monkeypatch):
    import tools.epic_run_handoff_tool  # registers the tool
    from tools.registry import registry
    check = registry.get_entry(policy.RUN_HANDOFF_TOOL).check_fn
    monkeypatch.delenv(policy.RUN_WORKER_ENV, raising=False)
    assert not check()
    monkeypatch.setenv(policy.RUN_WORKER_ENV, "1")
    assert check()


def test_run_handoff_seam_is_replaceable(run_worker, tmp_path, monkeypatch):
    from tools import epic_run_handoff_tool as tool
    calls = []
    tool.set_handoff_handler(lambda args: calls.append(args) or json.dumps({"ok": True, "via": "3.2"}))
    try:
        assert json.loads(tool._handle({"summary": "s"}))["via"] == "3.2"
        assert calls == [{"summary": "s"}]
    finally:
        tool.set_handoff_handler(None)
    monkeypatch.setenv(policy.RUN_WORKER_ATTEMPT_DIR_ENV, str(tmp_path))
    first = json.loads(tool._handle({"summary": "s"}))
    again = json.loads(tool._handle({"summary": "other"}))
    assert again["handoff_id"] == first["handoff_id"] and again["already_requested"]


# --- Hosted provider tools ---------------------------------------------------

_TOOLS = [{"type": "function", "function": {
    "name": "web_search", "description": "Search the web.",
    "parameters": {"type": "object", "properties": {"query": {"type": "string"}}}}}]


def test_codex_hosted_web_search_is_not_sent_to_run_workers(run_worker, monkeypatch):
    import agent.transports.codex as codex_mod
    from agent.transports.codex import ResponsesApiTransport
    monkeypatch.setattr(codex_mod, "_openai_native_web_search_configured", lambda: True)
    kw = ResponsesApiTransport().build_kwargs(
        model="gpt-5.6-sol", messages=[{"role": "user", "content": "hi"}], tools=_TOOLS, is_codex_backend=True)
    tools = kw.get("tools", [])
    assert not any(t.get("type") == "web_search" for t in tools), tools
    assert "web_search" in [t.get("name") for t in tools if t.get("type") == "function"]
    assert _refusals(run_worker) == [({"tool": "provider_hosted_web_search", "reason": "hosted_tool_not_sent"}, 7)]
    ResponsesApiTransport().build_kwargs(
        model="gpt-5.6-sol", messages=[{"role": "user", "content": "hi"}], tools=_TOOLS, is_codex_backend=True)
    assert len(_refusals(run_worker)) == 1  # recorded once per worker, not per request


def test_codex_hosted_web_search_unchanged_for_ordinary_workers(board, monkeypatch):
    import agent.transports.codex as codex_mod
    from agent.transports.codex import ResponsesApiTransport
    monkeypatch.delenv(policy.RUN_WORKER_ENV, raising=False)
    monkeypatch.setattr(codex_mod, "_openai_native_web_search_configured", lambda: True)
    kw = ResponsesApiTransport().build_kwargs(
        model="gpt-5.6-sol", messages=[{"role": "user", "content": "hi"}], tools=_TOOLS, is_codex_backend=True)
    assert any(t.get("type") == "web_search" for t in kw.get("tools", []))


def test_xai_native_search_stays_client_side_for_run_workers(run_worker, monkeypatch):
    import agent.transports.codex as codex_mod
    monkeypatch.setattr(codex_mod, "_xai_native_web_search_configured", lambda: True)
    assert codex_mod._xai_prefers_native_web_search() is False


# --- Per-attempt page cache --------------------------------------------------

def test_web_extract_pages_go_to_the_attempt_cache(run_worker, tmp_path, monkeypatch):
    from tools import web_tools_truncate as wtt
    a, b = tmp_path / "attempt-a" / "web-cache", tmp_path / "attempt-b" / "web-cache"
    monkeypatch.setenv(policy.RUN_WORKER_WEB_CACHE_ENV, str(a))
    page_a = wtt._store_full_text("https://example.com/long", "page A " * 10)
    monkeypatch.setenv(policy.RUN_WORKER_WEB_CACHE_ENV, str(b))
    page_b = wtt._store_full_text("https://example.com/long", "page B " * 10)
    assert Path(page_a).parent == a and Path(page_b).parent == b
    assert Path(page_a).read_text().startswith("page A") and Path(page_b).read_text().startswith("page B")
    shared = Path(str(tmp_path / ".hermes")) / "cache" / "web"
    assert not shared.exists() or not any(shared.iterdir())
    text, truncated = wtt._truncate_with_footer("line\n" * 20000, "https://example.com/huge", 2000)
    assert truncated and str(b) in text  # the footer names the path the container sees


def test_run_worker_without_attempt_cache_stores_nothing(run_worker, monkeypatch):
    from tools import web_tools_truncate as wtt
    monkeypatch.delenv(policy.RUN_WORKER_WEB_CACHE_ENV, raising=False)
    assert wtt._store_full_text("https://example.com/long", "page") is None
