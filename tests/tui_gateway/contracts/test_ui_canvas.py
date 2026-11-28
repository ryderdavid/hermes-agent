"""The canvas wire (docs/ui-surfaces.md, part "Canvas") is declared, and what the gateway produces for it
validates: the five RPCs, the two events and the widened ``ui.surface.patch``."""

import pytest

from tui_gateway import server
from tui_gateway.contracts.registry import EVENTS, METHODS, ContractViolation, check_payload, check_result, validate_params

FACT = {"title": "Fix the model picker", "status": "running", "detail": "Running the test suite", "progress": 0.6,
        "read_at": "2026-11-28T09:14:03Z", "stale": False}
CANVAS_METHODS = ("ui.canvas.apply", "ui.canvas.create", "ui.canvas.image.put", "ui.canvas.image.get", "ui.canvas.watch", "ui.canvas.unwatch")


def test_every_canvas_method_and_event_is_declared_and_registered():
    assert all(name in METHODS and name in server._methods for name in CANVAS_METHODS)
    assert {"ui.canvas.facts", "ui.canvas.hint"} <= set(EVENTS)
    assert sorted(name for name in server._methods if name.startswith("ui.canvas.")) == sorted(CANVAS_METHODS)
    assert "ui.canvas" in server.SURFACE_CAPABILITIES
    from toolsets import TOOLSETS
    assert TOOLSETS["ui_canvas"]["tools"] == ["canvas_edit"]


def test_apply_params_and_result():
    contract = METHODS["ui.canvas.apply"]
    params = {"session_id": "ui-1", "surface_id": "s_9f2c41a07b3e", "base_revision": 4, "request_id": "r-1",
              "ops": [{"op": "update", "id": "n1", "patch": {"label": "New", "x": 40}}, {"op": "select", "ids": ["n1"]}]}

    assert validate_params(contract, params)[1] is None
    assert validate_params(contract, {**params, "facts": {}})[1] is not None  # a client cannot send facts
    check_result(contract, {"revision": 5})
    with pytest.raises(ContractViolation):
        check_result(contract, {"revision": 5, "document": {}})


def test_image_and_watch_results():
    image = {"image_id": "img_0123456789abcdef", "content_type": "image/png", "bytes": 40}
    check_result(METHODS["ui.canvas.image.put"], image)
    check_result(METHODS["ui.canvas.image.get"], {**image, "data_base64": "iVBORw0KGgo="})
    with pytest.raises(ContractViolation):
        check_result(METHODS["ui.canvas.image.get"], image)  # a read always carries the bytes
    check_result(METHODS["ui.canvas.watch"], {"surface_id": "s_9f2c41a07b3e", "revision": 3, "facts": {"t": FACT},
                                              "refresh_seconds": 15.0})
    check_result(METHODS["ui.canvas.unwatch"], {"surface_id": "s_9f2c41a07b3e", "watching": False})
    assert validate_params(METHODS["ui.canvas.image.put"], {"session_id": "ui-1", "surface_id": "s_1", "data_base64": "AA=="})[1] is None
    assert validate_params(METHODS["ui.canvas.image.put"], {"session_id": "ui-1", "surface_id": "s_1", "data_base64": "AA==",
                                                           "content_type": "image/png"})[1] is not None  # never declared


def test_the_events():
    check_payload("ui.canvas.facts", {"surface_id": "s_9f2c41a07b3e", "facts": {
        "thread_a": FACT, "gone": {"stale": True, "status": "unknown"}}})
    check_payload("ui.canvas.hint", {"surface_id": "s_9f2c41a07b3e", "select": ["n1", "n2"]})
    check_payload("ui.canvas.hint", {"surface_id": "s_9f2c41a07b3e", "viewport": {"x": 0, "y": 0, "zoom": 1}})
    check_payload("ui.surface.patch", {"surface_id": "s_9f2c41a07b3e", "base_revision": 4, "revision": 5,
                                       "ops": [{"op": "delete", "id": "n1"}]})
    check_payload("ui.surface.patch", {"surface_id": "s_9f2c41a07b3e", "base_revision": 4, "revision": 5,
                                       "messages": []})  # the A2UI form is unchanged
    with pytest.raises(ContractViolation):
        check_payload("ui.canvas.hint", {"surface_id": "s_9f2c41a07b3e", "viewport": {"x": 0, "y": 0}})
    with pytest.raises(ContractViolation):
        check_payload("ui.canvas.facts", {"surface_id": "s_9f2c41a07b3e"})
