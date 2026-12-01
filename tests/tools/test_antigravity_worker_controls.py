"""Antigravity worker controls on the existing Threads paths: ACP permissions become once/deny thread
approvals (never an "always" option, no session memory), cancel withdraws an open approval, steering is
refused until a version is verified, and a follow-up re-attaches the same ACP session."""

from __future__ import annotations

import threading
from unittest.mock import patch

import pytest

from agent.antigravity_permissions import PermissionRouter
from agent.antigravity_worker import close_all_workers
from tests.agent._antigravity_fixtures import new_session, read_log, sent_methods
from tests.waiting import wait_until

PARAMS = {"toolCall": {"title": "Create file notes.txt", "kind": "edit"},
          "options": [{"optionId": "a", "kind": "allow_always"}, {"optionId": "o", "kind": "allow_once"},
                      {"optionId": "r", "kind": "reject_once"}, {"optionId": "x", "kind": "reject_always"}]}


@pytest.fixture(autouse=True)
def _cleanup():
    yield
    close_all_workers("test_teardown")


def _cfg(**delegation):
    return patch("tools.delegate_tool_config._cfg", return_value=delegation)


def test_no_client_denies_unless_auto_mode_opted_in():
    router = PermissionRouter(None, "sa-1", "goal")
    with _cfg():
        assert router.ask(PARAMS) == "deny"
    with _cfg(subagent_auto_approve=True):  # ask mode with nobody to ask: still deny (D9)
        assert router.ask(PARAMS) == "deny"
    with _cfg(subagent_approval="auto", subagent_auto_approve=True):
        assert router.ask(PARAMS) == "once"


@pytest.mark.parametrize("answer,expected", [("once", "once"), ("always", "once"), ("session", "once"),
                                             ("deny", "deny")])
def test_client_answer_is_scoped_to_one_request(answer, expected):
    from tools import approval
    seen = []

    def notify(payload):
        seen.append(payload)
        threading.Thread(target=approval.resolve_gateway_approval, args=("sess-1", answer)).start()
    approval.register_gateway_notify("sess-1", notify)
    try:
        with _cfg():
            assert PermissionRouter("sess-1", "sa-1", "do a thing").ask(PARAMS) == expected
    finally:
        approval.unregister_gateway_notify("sess-1")
    data = seen[0]
    assert data["choices"] == ["once", "deny"] and data["subagent_id"] == "sa-1" and data["goal"] == "do a thing"
    assert data["allow_permanent"] is False and data["allow_session"] is False
    assert not approval.is_approved("sess-1", "antigravity_acp_permission")  # nothing persisted


@pytest.mark.parametrize("answer,option", [("once", "opt-allow-once"), ("deny", "opt-reject-once"),
                                           ("always", "opt-reject-once"), (None, "opt-reject-once")])
def test_session_selects_one_time_options_only(tmp_path, answer, option):
    # The router (above) already narrows a person's answer to once/deny; the session sends allow_once only for
    # "once", so no raw answer can ever select an always option.
    session, log = new_session(tmp_path, "permission", on_permission=lambda params: answer)
    session.start()
    states = []
    session.on_state = states.append
    outcome = session.prompt("make a file")
    session.close()
    replies = [e["frame"]["result"] for e in read_log(log) if e.get("event") == "recv"
               and e["frame"].get("id") == "perm-1"]
    assert replies == [{"outcome": {"outcome": "selected", "optionId": option}}]
    assert outcome.status == "completed" and "waiting" in states


def test_cancel_withdraws_open_permission(tmp_path):
    asked, withdrawn = threading.Event(), []
    release = threading.Event()

    def ask(params):
        asked.set()
        release.wait(10)
        return "once"
    session, log = new_session(tmp_path, "permission", on_permission=ask, on_permission_cancel=withdrawn.append)
    session.start()
    outcome = session.prompt("make a file", interrupted=asked.is_set)
    release.set()
    assert outcome.status == "interrupted" and len(withdrawn) == 1
    replies = [e["frame"]["result"] for e in read_log(log) if e.get("event") == "recv"
               and e["frame"].get("id") == "perm-1"]
    assert replies == [{"outcome": {"outcome": "cancelled"}}]


def test_router_withdraw_cancels_the_gateway_request():
    from tools import approval
    router = PermissionRouter("sess-2", "sa-2", "g")
    approval.register_gateway_notify("sess-2", lambda payload: None)
    result = {}
    try:
        with _cfg():
            t = threading.Thread(target=lambda: result.setdefault("v", router.ask(PARAMS)))
            t.start()
            assert wait_until(lambda: approval.list_gateway_approvals("sess-2"), timeout=5)
            router.withdraw(PARAMS)
            t.join(5)
    finally:
        approval.unregister_gateway_notify("sess-2")
    assert result["v"] == "deny" and approval.list_gateway_approvals("sess-2") == []


def test_steer_refused_until_verified(tmp_path):
    from agent.antigravity_worker import AntigravityWorker
    from agent.transports.antigravity_acp_options import Requested
    from tools.delegate_tool_worker_rows import deliver_steer, steer_refusal_reason
    session, log = new_session(tmp_path, "steer")
    session.start()
    worker = AntigravityWorker(session.settings, session.executable, "1.5.21", session.cwd, Requested(None),
                               Requested(None), "x", session=session)

    class Child:
        _antigravity_worker = worker
    result = {}
    t = threading.Thread(target=lambda: result.setdefault("o", session.prompt("work")))
    t.start()
    assert wait_until(lambda: session.state == "active", timeout=5)
    assert deliver_steer(Child(), "change course") is False
    assert "not verified" in steer_refusal_reason(Child()) and "follow-up" in steer_refusal_reason(Child())
    with patch("agent.transports.antigravity_acp_session.VERIFIED_STEER_VERSIONS", frozenset({"1.5.21"})):
        assert deliver_steer(Child(), "change course") is True
    t.join(10)
    assert result["o"].status == "completed"
    assert any(e.get("event") == "steer_prompt" and e["text"] == "change course" for e in read_log(log))
    session.close()


def test_registry_row_for_external_worker_never_accepts_steer(tmp_path):
    from agent.antigravity_worker import AntigravityWorker
    from agent.transports.antigravity_acp_options import Requested
    from tools.delegate_tool_registry import _register_subagent, _unregister_subagent, steer_subagent

    class Child:
        model = None
    child = Child()
    child._antigravity_worker = AntigravityWorker(object(), "agy", "1.5.21", "/tmp", Requested(None), Requested(None),
                                                  "x", child=child)
    _register_subagent({"subagent_id": "sa-steer", "agent": child, "status": "running"})
    try:
        assert steer_subagent("sa-steer", "hello") is False
        from tools.delegate_tool_registry import list_active_subagents
        row = next(r for r in list_active_subagents() if r["subagent_id"] == "sa-steer")
        assert row["worker_state"] == "starting" and row["model"] is None and "model" not in row["runtime"]
    finally:
        _unregister_subagent("sa-steer")


def test_reselect_mid_session_refused_through_session(tmp_path):
    session, log = new_session(tmp_path)
    session.start()
    session.prompt("hi")
    from agent.transports.antigravity_acp import AntigravityWorkerError
    from agent.transports.antigravity_acp_options import Requested
    with pytest.raises(AntigravityWorkerError):
        session.select(Requested(None), Requested("low"))
    assert "session/set_config_option" not in sent_methods(log)
    session.close()


def test_gateway_no_client_denies_worker_permission_despite_native_auto_approve():
    """Ask mode, the gateway found no client that can answer: an Antigravity permission is denied even
    with subagent_auto_approve on, while a native thread's approval keeps the native auto-approve."""
    from agent.antigravity_permissions import PATTERN_KEY
    from tui_gateway.methods_threads import _thread_approval_without_a_person
    worker = {"subagent_id": "sa-1", "request_id": "r1", "command": "Create file", "pattern_key": PATTERN_KEY}
    native = {"subagent_id": "sa-2", "request_id": "r2", "command": "rm x", "pattern_key": "rm"}
    with _cfg(subagent_auto_approve=True), patch("tools.approval.resolve_gateway_approval") as resolve:
        assert not _thread_approval_without_a_person(worker, "sk", asked=False)  # ask mode: a person first
        assert _thread_approval_without_a_person(worker, "sk", asked=True)
        assert _thread_approval_without_a_person(native, "sk", asked=True)
    assert [(c.args[1], c.kwargs["request_id"]) for c in resolve.call_args_list] == [("deny", "r1"), ("once", "r2")]
