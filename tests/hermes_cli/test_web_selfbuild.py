"""Self-build REST: the run list for a client without a socket, and a build's APK bytes."""

from __future__ import annotations

import pytest

pytest.importorskip("fastapi")
from starlette.testclient import TestClient

from hermes_cli.web_routers import selfbuild as routes
from tests.gateway.selfbuild.conftest import make_world


@pytest.fixture
def world(tmp_path):
    return make_world(tmp_path)


FIX = {"write": {"feature.txt": "fixed\n"}, "summary": "- The picker keeps its rows."}


@pytest.fixture
def client(world, monkeypatch):
    from hermes_cli.web_server import _SESSION_HEADER_NAME, _SESSION_TOKEN, app
    monkeypatch.setattr(routes, "_service", lambda: world.service)
    c = TestClient(app)
    c.headers[_SESSION_HEADER_NAME] = _SESSION_TOKEN
    return c


def test_runs_are_the_same_body_as_the_rpc_list(world, client):
    assert client.get("/api/selfbuild/runs").json() == {"runs": [], "channels": world.service.store.channels(), "enabled": True}
    world.plan(FIX)
    world.service.start("@Hermes app: one")
    world.plan({"write": {"bad.txt": "x"}, "summary": "- a"}, {"summary": "- b"})
    world.service.start("@Hermes app: two")

    body = client.get("/api/selfbuild/runs?limit=50").json()

    assert body == world.service.list(50)
    assert [run["state"] for run in body["runs"]] == ["failed", "ready"]
    assert len(client.get("/api/selfbuild/runs?limit=1").json()["runs"]) == 1


def test_apk_bytes_come_with_the_android_media_type_and_404_without_an_apk(world, client):
    world.plan(FIX)
    app_run = world.service.start("@Hermes app: one")
    world.plan(FIX)
    gateway_run = world.service.start("@Hermes gateway: cron jobs run twice")

    resp = client.get(f"/api/selfbuild/builds/{app_run['build']['id']}/apk")

    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/vnd.android.package-archive"
    assert resp.content == world.service.apk_path(app_run["build"]["id"]).read_bytes()
    assert len(resp.content) == app_run["build"]["apk"]["size"]
    assert client.get(f"/api/selfbuild/builds/{gateway_run['build']['id']}/apk").status_code == 404
    assert client.get("/api/selfbuild/builds/app-dev-9999/apk").status_code == 404
    assert client.get("/api/selfbuild/builds/..%2F..%2Fchannels/apk").status_code == 404


def test_the_routes_need_the_dashboard_session(world):
    from hermes_cli.web_server import app
    assert TestClient(app).get("/api/selfbuild/runs").status_code in (401, 403)
