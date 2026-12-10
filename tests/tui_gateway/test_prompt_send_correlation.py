"""prompt.submit ``client_send_id`` (hmy-mf90): a client-generated diagnostic id the gateway logs with
each phase of one send, so a client that could not tell whether its send landed can be matched to
what the gateway actually did (received -> ack -> turn accepted -> turn finished).

* The param is part of the contract (an unknown key is refused with 4000, which is why the gateway
  advertises ``prompt.submit.client_send_id`` and clients send the key only when it is advertised).
* The id is logged as metadata only: never prompt content, and a malformed id is dropped, not echoed.
* The id never changes admission.
"""

from __future__ import annotations

import logging
import threading
import types

from tui_gateway import server
from tui_gateway.contracts import registry as contracts

SECRET_PROMPT = "please rotate QDRANT_API_KEY=hunter2-super-secret now"


def _records(caplog, needle):
    return [r.getMessage() for r in caplog.records if needle in r.getMessage()]


def test_contract_accepts_client_send_id_and_still_refuses_unknown_keys():
    contract = contracts.METHODS["prompt.submit"]
    params, problem = contracts.validate_params(
        contract, {"session_id": "s", "text": "hi", "client_send_id": "0f0e-send"})
    assert problem is None and params["client_send_id"] == "0f0e-send"
    # An older gateway answers this way for a key it does not know: the client must gate on the
    # advertised capability instead of assuming unknown params are ignored.
    _, problem = contracts.validate_params(contract, {"session_id": "s", "text": "hi", "send_tag": "x"})
    assert problem is not None and "send_tag" in problem


def test_capability_is_advertised_on_session_info():
    assert "prompt.submit.client_send_id" in server.PROMPT_CAPABILITIES
    info = server._lazy_info_route({"session_key": "k"}, {"model": "m"})
    assert "prompt.submit.client_send_id" in info["capabilities"]


def test_accepted_send_logs_received_and_ack_without_content(monkeypatch, caplog):
    seen = {}

    def admit(rid, params, client_send_id=None):
        seen["client_send_id"] = client_send_id
        return {"jsonrpc": "2.0", "id": rid, "result": {"status": "streaming", "user_row_id": 7}}

    monkeypatch.setattr(server, "_admit_prompt_submit", admit)
    with caplog.at_level(logging.INFO, logger="tui_gateway.server"):
        response = server._methods["prompt.submit"]("rid", {
            "session_id": "ui-1", "text": SECRET_PROMPT, "client_send_id": "send-abc"})

    assert response["result"]["status"] == "streaming"
    assert seen["client_send_id"] == "send-abc"
    lines = _records(caplog, "prompt send:")
    assert len(lines) == 2
    assert "send_id=send-abc" in lines[0] and "phase=received" in lines[0]
    assert "phase=ack outcome=accepted status=streaming user_row=yes" in lines[1]
    assert all("hunter2" not in line and "QDRANT" not in line for line in lines)


def test_refused_send_logs_code_and_reason(monkeypatch, caplog):
    monkeypatch.setattr(server, "_admit_prompt_submit", lambda rid, params, client_send_id=None: {
        "jsonrpc": "2.0", "id": rid,
        "error": {"code": 4090, "message": "busy", "data": {"reason": "SESSION_OWNER_BUSY"}}})
    with caplog.at_level(logging.INFO, logger="tui_gateway.server"):
        response = server._methods["prompt.submit"]("rid", {
            "session_id": "ui-1", "text": SECRET_PROMPT, "client_send_id": "send-def"})
    assert response["error"]["code"] == 4090
    (ack,) = [line for line in _records(caplog, "prompt send:") if "phase=ack" in line]
    assert "send_id=send-def" in ack and "outcome=refused code=4090 reason=SESSION_OWNER_BUSY" in ack


def test_send_without_or_with_malformed_id_logs_nothing_and_admits_normally(monkeypatch, caplog):
    calls = []

    def admit(rid, params, client_send_id=None):
        calls.append(client_send_id)
        return {"jsonrpc": "2.0", "id": rid, "result": {"status": "queued"}}

    monkeypatch.setattr(server, "_admit_prompt_submit", admit)
    with caplog.at_level(logging.INFO, logger="tui_gateway.server"):
        for extra in ({}, {"client_send_id": "has spaces\nand a newline"}, {"client_send_id": "x" * 65}):
            server._methods["prompt.submit"]("rid", {"session_id": "ui-1", "text": "hi", **extra})
    assert calls == [None, None, None]
    assert _records(caplog, "prompt send:") == []


class _InlineThread:
    def __init__(self, target=None, daemon=None, args=(), kwargs=None, name=None):
        self._target, self._args, self._kwargs = target, args, kwargs or {}

    def start(self):
        if self._target is not None:
            self._target(*self._args, **self._kwargs)

    def is_alive(self):
        return False

    def join(self, timeout=None):
        return None


def test_turn_accept_and_finish_records_carry_the_send_id(monkeypatch, tmp_path, caplog):
    monkeypatch.setattr(server, "_emit", lambda *a, **k: None)
    monkeypatch.setattr(server, "_wire_callbacks", lambda sid: None)
    monkeypatch.setattr(server, "_sync_agent_model_with_config", lambda sid, session: None)
    monkeypatch.setattr(server, "_session_cwd", lambda session: str(tmp_path))
    monkeypatch.setattr(server, "_register_session_cwd", lambda session: None)
    monkeypatch.setattr(server, "_tts_stream_begin", lambda: None)
    monkeypatch.setattr(server, "_sync_session_key_after_compress", lambda *a, **k: None)
    monkeypatch.setattr(server, "_get_usage", lambda agent: {})
    monkeypatch.setattr(server.threading, "Thread", _InlineThread)
    agent = types.SimpleNamespace(
        session_id="agent-sid-1", run_conversation=lambda *a, **k: {"final_response": "done"},
        clear_interrupt=lambda: None)
    session = {
        "agent": agent, "session_key": "gw-session-key", "history": [], "history_lock": threading.Lock(),
        "history_version": 0, "running": True, "attached_images": [], "image_counter": 0, "cols": 80,
        "slash_worker": None, "show_reasoning": False, "tool_progress_mode": "all", "inflight_turn": None}

    with caplog.at_level(logging.INFO, logger="tui_gateway.server"):
        server._run_prompt_submit("rid", "ui-sid", session, SECRET_PROMPT, client_send_id="send-xyz")

    (accepted,) = _records(caplog, "tui prompt accepted")
    (finished,) = _records(caplog, "tui turn finished")
    assert accepted.endswith("send_id=send-xyz")
    assert finished.endswith("send_id=send-xyz")
    assert "hunter2" not in accepted and "hunter2" not in finished


def test_handler_threads_the_send_id_into_the_turn(monkeypatch, tmp_path):
    """End to end through the real admission: the accepted turn's run receives the same id."""
    from hermes_state import SessionDB

    db = SessionDB(db_path=tmp_path / "state.db")
    monkeypatch.setattr(server, "_get_db", lambda: db)
    monkeypatch.setattr(server, "_schedule_agent_build", lambda _sid: None)
    monkeypatch.setattr(server, "_schedule_session_cap_enforcement", lambda: None)
    monkeypatch.setattr(server, "_register_session_cwd", lambda _session: None)
    created = server.handle_request(
        {"id": "c", "method": "session.create", "params": {"cols": 96, "source": "desktop"}})
    sid = created["result"]["session_id"]
    runs = []
    monkeypatch.setattr(server.threading, "Thread", _InlineThread)
    monkeypatch.setattr(server, "_start_agent_build", lambda *args: None)
    monkeypatch.setattr(server, "_restart_completed_failed_agent_build", lambda *args: False)
    monkeypatch.setattr(server, "_run_after_agent_ready", lambda *args, **kwargs: runs.append(kwargs))
    try:
        response = server.handle_request({"id": "p", "method": "prompt.submit", "params": {
            "session_id": sid, "text": "hello", "client_send_id": "send-e2e"}})
        assert response["result"]["status"] == "streaming"
        assert runs == [{"client_send_id": "send-e2e"}]
    finally:
        server._sessions.pop(sid, None)
        db.close()
