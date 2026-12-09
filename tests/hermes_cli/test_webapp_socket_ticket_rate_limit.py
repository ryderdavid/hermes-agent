"""``POST /api/webapp/socket-ticket`` has the per-peer budget of ``/api/auth/ws-ticket``
(hermes-agent-m82.14): a reconnect storm gets 429 with ``Retry-After`` and one coalesced audit line,
a normal reconnect does not, and the two routes draw from one budget per peer."""
import json

import pytest

from tests.hermes_cli.test_webapp_socket_tickets import _SESSION, serve_webapp

PHONE = "100.70.101.118"


@pytest.fixture
def limited(tmp_path, monkeypatch):
    from hermes_cli.dashboard_auth import audit, request_utils, ticket_rate_limit

    webapp = serve_webapp(tmp_path, monkeypatch)
    audit._reset_for_tests()
    ticket_rate_limit.reset()
    peer = {"ip": PHONE}
    monkeypatch.setattr(request_utils, "client_ip", lambda request: peer["ip"])
    yield webapp.client, peer, tmp_path / ".hermes" / "logs" / "dashboard-auth.log"
    ticket_rate_limit.reset()
    audit._reset_for_tests()


def _post(client, socket="gateway"):
    return client.post("/api/webapp/socket-ticket", params={"socket": socket}, headers=_SESSION)


def test_a_normal_reconnect_is_unaffected(limited):
    client, _, _ = limited
    for socket in ("gateway", "speak-stream", "transcribe-stream", "gateway", "gateway"):
        assert _post(client, socket).status_code == 200


def test_storm_past_the_budget_gets_429_with_retry_after_and_one_counted_audit_line(limited):
    from hermes_cli.dashboard_auth import audit, ticket_rate_limit

    client, peer, log = limited
    assert [_post(client).status_code for _ in range(ticket_rate_limit.RATE_MAX)] == [200] * 20
    refused = [_post(client) for _ in range(30)]
    assert {r.status_code for r in refused} == {429}
    assert 1 <= int(refused[0].headers["Retry-After"]) <= ticket_rate_limit.RATE_WINDOW_SEC
    assert "ticket" not in refused[0].json()

    peer["ip"] = "100.110.97.10"  # another device keeps its own budget
    assert _post(client).status_code == 200

    audit.flush()
    lines = [json.loads(line) for line in log.read_text().splitlines()]
    limited_lines = [e for e in lines if e["event"] == "ws_ticket_rate_limited"]
    assert len(limited_lines) == 2, "30 refusals: the first line plus one counted line"
    first, counted = limited_lines
    assert (first["ip"], first["socket"], first["provider"]) == (PHONE, "gateway", "session-token")
    assert "count" not in first and counted["count"] == 29
    assert not any("ticket" in e for e in lines)


def test_budget_frees_up_after_the_window(limited, monkeypatch):
    from hermes_cli.dashboard_auth import ticket_rate_limit

    client, _, _ = limited
    now = [1000.0]
    monkeypatch.setattr(ticket_rate_limit.time, "monotonic", lambda: now[0])
    for _ in range(ticket_rate_limit.RATE_MAX):
        assert _post(client).status_code == 200
    assert _post(client).status_code == 429
    now[0] += ticket_rate_limit.RATE_WINDOW_SEC + 0.01
    assert _post(client).status_code == 200


@pytest.mark.parametrize("ip", ["127.0.0.1", "::1", "testclient"])
def test_loopback_and_non_ip_peers_get_the_larger_budget(limited, ip):
    from hermes_cli.dashboard_auth import ticket_rate_limit

    client, peer, _ = limited
    peer["ip"] = ip
    for _ in range(ticket_rate_limit.RATE_MAX + 5):
        assert _post(client).status_code == 200
    assert ticket_rate_limit.RATE_MAX_LOCAL == 200


def test_one_budget_per_peer_across_both_ticket_routes(limited):
    """``/api/auth/ws-ticket`` spends through ``ticket_rate_limit.retry_after`` too: a peer that used
    its budget there gets 429 here, so alternating routes does not double its rate."""
    from hermes_cli.dashboard_auth import ticket_rate_limit

    client, _, _ = limited
    for _ in range(ticket_rate_limit.RATE_MAX - 1):
        assert ticket_rate_limit.retry_after(PHONE) == 0
    assert _post(client).status_code == 200
    assert _post(client).status_code == 429


def test_a_refused_mint_spends_no_budget(limited):
    """Unauthenticated or unknown-socket requests are refused before the budget is touched."""
    from hermes_cli.dashboard_auth import ticket_rate_limit

    client, _, _ = limited
    for _ in range(ticket_rate_limit.RATE_MAX + 5):
        assert client.post("/api/webapp/socket-ticket", params={"socket": "gateway"}).status_code == 401
        assert _post(client, "nope").status_code == 400
    assert _post(client).status_code == 200
