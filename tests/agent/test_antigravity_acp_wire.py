"""ACP wire client against the fake ``agy acp``: request/reply routing, notification and agent-request
queues, stderr capture, and the transport-lost error when the process dies."""

from __future__ import annotations

import os

import pytest

from agent.transports.antigravity_acp import (
    AntigravityACPClient, AntigravityACPError, AntigravityACPTransportError,
)
from tests.agent._antigravity_fixtures import make_agy, sent_methods
from tests.waiting import wait_until


@pytest.fixture
def client_for(tmp_path):
    made = []

    def start(mode="ok"):
        shim, log = make_agy(tmp_path, mode)
        client = AntigravityACPClient([str(shim), "acp"], env=dict(os.environ), cwd=str(tmp_path))
        made.append(client)
        return client, log
    yield start
    for client in made:
        client.terminate(grace=1.0)


def _handshake(client):
    init = client.request("initialize", {"protocolVersion": 1, "clientCapabilities": {}}, timeout=10)
    new = client.request("session/new", {"cwd": "/tmp", "mcpServers": []}, timeout=10)
    return init, new


def test_request_reply_and_notifications(client_for):
    client, log = client_for("ok")
    init, new = _handshake(client)
    assert init["protocolVersion"] == 1 and new["sessionId"]
    pending = client.send_request("session/prompt", {"sessionId": new["sessionId"],
                                                     "prompt": [{"type": "text", "text": "hi"}]})
    assert wait_until(lambda: pending.poll() is not None, timeout=10)
    assert pending.poll() == {"stopReason": "end_turn"}
    updates = []
    while (note := client.take_notification()) is not None:
        updates.append(note["params"]["update"]["sessionUpdate"])
    assert updates[0] == "agent_thought_chunk" and "agent_message_chunk" in updates
    assert sent_methods(log)[:3] == ["initialize", "session/new", "session/prompt"]


def test_agent_request_queue_and_respond(client_for):
    client, _ = client_for("permission")
    _, new = _handshake(client)
    pending = client.send_request("session/prompt", {"sessionId": new["sessionId"], "prompt": []})
    request = wait_until(lambda: client.take_agent_request(timeout=0.1), timeout=10)
    assert request["method"] == "session/request_permission"
    client.respond(request["id"], {"outcome": {"outcome": "selected", "optionId": "opt-reject-once"}})
    assert wait_until(lambda: pending.poll() is not None, timeout=10)


def test_error_reply_raises(client_for):
    client, _ = client_for("auth_required")
    client.request("initialize", {"protocolVersion": 1, "clientCapabilities": {}}, timeout=10)
    with pytest.raises(AntigravityACPError) as exc:
        client.request("session/new", {"cwd": "/tmp", "mcpServers": []}, timeout=10)
    assert exc.value.code == -32000 and not isinstance(exc.value, AntigravityACPTransportError)


def test_transport_lost_and_stderr_capture(client_for):
    client, _ = client_for("crash_mid_turn")
    _, new = _handshake(client)
    pending = client.send_request("session/prompt", {"sessionId": new["sessionId"], "prompt": []})
    with pytest.raises(AntigravityACPTransportError):
        wait_until(lambda: pending.poll(timeout=0.1), timeout=10)
    assert client.returncode() == 3
    assert any("worker crashed" in line for line in client.stderr_tail())
    with pytest.raises(AntigravityACPTransportError):
        client.terminate(grace=1.0)
        client.request("session/close", {}, timeout=1)


def test_timeout_names_the_method(client_for):
    client, _ = client_for("hang_startup")
    with pytest.raises(TimeoutError, match="initialize"):
        client.request("initialize", {"protocolVersion": 1}, timeout=0.5)
