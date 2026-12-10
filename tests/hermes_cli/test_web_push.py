"""Push REST: what the gateway can send, and the device registry (docs/push-protocol.md)."""

from __future__ import annotations

import json

import pytest

pytest.importorskip("fastapi")
from starlette.testclient import TestClient

from gateway.push.fcm import Fcm
from gateway.push.service import PushService
from hermes_cli.web_routers import push as routes

TOKEN = "tok-" + "b" * 40


@pytest.fixture
def client(tmp_path, monkeypatch):
    from hermes_cli.web_server import _SESSION_HEADER_NAME, _SESSION_TOKEN, app
    account = tmp_path / "sa.json"
    account.write_text(json.dumps({"project_id": "hermes-test"}))
    service = PushService(tmp_path / "home", fcm=Fcm(str(account), token=lambda: "access"))
    monkeypatch.setattr(routes, "_push", lambda: service)
    c = TestClient(app)
    c.headers[_SESSION_HEADER_NAME] = _SESSION_TOKEN
    return c


def test_register_list_and_unregister(client):
    assert client.get("/api/push").json() == {
        "providers": {"fcm": {"available": True, "project_id": "hermes-test"}}, "devices": []}

    put = client.put("/api/push/devices/device-0001",
                     json={"provider": "fcm", "token": TOKEN, "app": "a.b", "name": "Fold8"})
    assert put.status_code == 200
    device = put.json()["device"]
    assert device["name"] == "Fold8" and "token" not in device
    assert client.get("/api/push").json()["devices"] == [device]

    assert client.delete("/api/push/devices/device-0001").status_code == 204
    assert client.delete("/api/push/devices/device-0001").status_code == 204
    assert client.get("/api/push").json()["devices"] == []


def test_refusals(client):
    assert client.put("/api/push/devices/x", json={"provider": "fcm", "token": TOKEN}).status_code == 400
    assert client.put("/api/push/devices/device-0001", json={"provider": "apns", "token": TOKEN}).status_code == 400
    other = client.put("/api/push/devices/device-0001",
                       json={"provider": "fcm", "token": TOKEN, "project_id": "another"})
    assert other.status_code == 409 and "different Firebase project" in other.json()["detail"]


def test_the_routes_need_the_dashboard_session(client):
    del client.headers[next(k for k in client.headers if k.lower().startswith("x-hermes"))]
    assert client.get("/api/push").status_code in (401, 403)
