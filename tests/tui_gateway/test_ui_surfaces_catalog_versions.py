"""The gateway validates a ``ui_render`` write against the Hermes catalog its viewers share (openspec
hermes-catalog-v1-1, task 1.3): version 1.1 when every capable viewer draws it, version 1 otherwise."""

import socket

import pytest

from tests.tui_gateway import test_ui_surfaces as surface_tests
from tui_gateway import server
from ui_surfaces import a2ui

gw = surface_tests.gw  # the fixture of the card tests

V1 = a2ui.HERMES_V1_CATALOG_ID
V1_1 = a2ui.HERMES_CATALOG_ID
METRIC_WITHOUT_AS_OF = {"name": "latency", "title": "Latency", "fallback_text": "p95 latency is 230 ms.",
                        "a2ui": 'root = Metric("p95 latency", "230 ms", provenance="measured", unit="ms")'}
CHART_WITHOUT_PROVENANCE = {"name": "cost", "title": "Cost", "fallback_text": "Cost rose from $40 to $51.",
                            "a2ui": 'root = Chart("line", [{name: "Cost", points: [{x: 1, y: 40}, {x: 2, y: 51}]}], '
                                    '"Cost rose from $40 to $51.")'}


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise OSError("tests make no network connections")
    monkeypatch.setattr(socket.socket, "connect", refuse)


def _surfaces(*catalogs: str) -> dict:
    return {"schema": 1, "renderers": {"a2ui": {"versions": ["1.0"], "catalogs": list(catalogs)}}}


def _two_viewers(gw, phone: tuple, tablet: tuple):
    second = surface_tests._transport()
    gw.sessions["ui-1"]["transport"] = server.FanoutTransport(gw.phone, second)
    gw.advertise(gw.phone, _surfaces(*phone))
    gw.advertise(second, _surfaces(*tablet))


def test_a_chart_without_provenance_is_refused_for_a_v1_1_viewer_and_nothing_is_sent(gw):
    gw.advertise(surfaces=_surfaces(V1_1, V1))

    result = gw.render(CHART_WITHOUT_PROVENANCE)

    assert result["reason"] == "missing_provenance" and "has no provenance" in result["error"]
    assert gw.emitted == [] and gw.store.find_by_name("chat", "cost") is None


def test_viewer_on_version_1_only_a_metric_without_as_of_is_accepted(gw):
    gw.advertise(surfaces=_surfaces(V1))

    result = gw.render(METRIC_WITHOUT_AS_OF)

    assert result["viewer_can_draw"] is True
    stored = gw.store.find_by_name("chat", "latency")
    assert stored.catalog_id == V1
    (component,) = gw.store.get("chat", stored.surface_id).payload["messages"][0]["createSurface"]["components"]
    assert "provenance" not in component and "unit" not in component  # a version 1 payload
    (event, _sid, payload), = gw.emitted
    assert event == "ui.surface.snapshot" and payload["surface"]["catalog_id"] == V1


def test_two_viewers_one_on_version_1_validate_against_version_1(gw):
    _two_viewers(gw, phone=(V1_1, V1), tablet=(V1,))

    accepted = gw.render(METRIC_WITHOUT_AS_OF)

    assert accepted["viewer_can_draw"] is True
    assert gw.store.find_by_name("chat", "latency").catalog_id == V1


def test_two_viewers_both_on_version_1_1_validate_against_version_1_1(gw):
    _two_viewers(gw, phone=(V1_1, V1), tablet=(V1_1,))

    refused = gw.render(METRIC_WITHOUT_AS_OF)
    drawn = gw.render({**METRIC_WITHOUT_AS_OF, "a2ui": METRIC_WITHOUT_AS_OF["a2ui"][:-1] + ', as_of="2026-12-07T14:02:00Z")'})

    assert refused["reason"] == "missing_provenance" and "has no as_of" in refused["error"]
    assert drawn["viewer_can_draw"] is True
    stored = gw.store.find_by_name("chat", "latency")
    assert stored.catalog_id == V1_1
    (component,) = gw.store.get("chat", stored.surface_id).payload["messages"][0]["createSurface"]["components"]
    assert (component["provenance"], component["unit"], component["as_of"]) == ("measured", "ms", "2026-12-07T14:02:00Z")


def test_with_no_capable_viewer_the_surface_is_stored_against_version_1_1(gw):
    assert gw.render(METRIC_WITHOUT_AS_OF)["reason"] == "missing_provenance"
    assert gw.render(CHART_WITHOUT_PROVENANCE)["reason"] == "missing_provenance"


# ── Sequence and frames (hermes-catalog-v1-1 tasks 5.1, 6.1) ──────────────────────────────

SEQUENCE = {"name": "handshake", "title": "Handshake", "fallback_text": "The client says hello; the server answers.",
            "a2ui": 'root = Sequence([{id: "client", label: "Client"}, {id: "server", label: "Server"}], '
                    '[{from: "client", to: "server", label: "hello", id: "hi"}, {from: "server", to: "client", '
                    'label: "hello back", kind: "reply"}], "The client says hello; the server answers.", '
                    '[{highlight: ["hi"], note: "The client starts."}])'}
FRAMED_DIAGRAM = {"name": "flow", "title": "Flow", "fallback_text": "Build, then ship.",
                  "a2ui": 'root = Diagram([{id: "build", label: "Build"}, {id: "ship", label: "Ship"}], '
                          '[{from: "build", to: "ship"}], "Build, then ship.", '
                          'frames=[{highlight: ["build"], note: "First the build."}])'}


def test_a_sequence_with_frames_is_drawn_for_a_v1_1_viewer(gw):
    gw.advertise(surfaces=_surfaces(V1_1, V1))

    assert gw.render(SEQUENCE)["viewer_can_draw"] is True

    (event, _sid, payload), = gw.emitted
    (component,) = payload["surface"]["payload"]["messages"][0]["createSurface"]["components"]
    assert event == "ui.surface.snapshot" and payload["surface"]["catalog_id"] == V1_1
    assert component["component"] == "Sequence" and component["frames"][0]["highlight"] == ["hi"]


def test_a_sequence_is_refused_when_a_viewer_draws_version_1_only_and_nothing_is_sent(gw):
    _two_viewers(gw, phone=(V1_1, V1), tablet=(V1,))

    result = gw.render(SEQUENCE)

    assert result["reason"] == "unknown_component"
    assert "Sequence is new in Hermes catalog 1.1" in result["error"] and "Draw a Diagram" in result["error"]
    assert gw.emitted == [] and gw.store.find_by_name("chat", "handshake") is None


def test_a_v1_only_viewer_gets_the_diagram_without_its_frames(gw):
    gw.advertise(surfaces=_surfaces(V1))

    assert gw.render(FRAMED_DIAGRAM)["viewer_can_draw"] is True

    (_event, _sid, payload), = gw.emitted
    (component,) = payload["surface"]["payload"]["messages"][0]["createSurface"]["components"]
    assert payload["surface"]["catalog_id"] == V1 and "frames" not in component
