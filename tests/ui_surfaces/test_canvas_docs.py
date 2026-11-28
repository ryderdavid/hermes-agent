"""docs/ui-surfaces.md is what the Android app and the canvas page are coded against: every canvas method,
event, tool, refusal and limit this gateway serves is named in its Canvas part."""

from pathlib import Path

from tui_gateway import server
from tui_gateway.contracts.registry import EVENTS, METHODS
from ui_surfaces import canvas, canvas_facts, limits

DOC = (Path(__file__).resolve().parents[2] / "docs" / "ui-surfaces.md").read_text(encoding="utf-8-sig")
CANVAS = DOC[DOC.index("\n# Canvas\n"):]


def test_every_canvas_method_event_tool_and_capability_is_documented():
    served = [name for name in server._methods if name.startswith("ui.canvas.")]
    declared = [name for name in (*METHODS, *EVENTS) if name.startswith("ui.canvas.")]

    assert len(served) == 5 and set(served) <= set(declared)
    for name in (*declared, "ui.surface.patch", "ui.surface.snapshot", "ui.surface.get", "canvas_edit", "ui_canvas"):
        assert f"`{name}`" in CANVAS or name in CANVAS, name
    assert "| `ui.canvas` | renderer `canvas`" in DOC  # the capability row no longer says "later"


def test_every_refusal_limit_and_status_is_documented():
    for reason, code in canvas.REFUSAL_CODES.items():
        assert f"`{reason}`" in CANVAS and f"`{code}`" in CANVAS, reason
    for name, value in limits.CANVAS_LIMITS.items():
        assert name in CANVAS, name
        for part in (value if isinstance(value, list) else [value]):
            assert str(part) in CANVAS, name
    for value in (limits.CANVAS_MAX_LABEL_CHARS, limits.CANVAS_MAX_DATA_BYTES, limits.CANVAS_MAX_CHANGED_IDS):
        assert str(value) in CANVAS
    for word in (*canvas_facts.STATUSES, *canvas_facts.REF_KINDS, *canvas.KNOWN_KINDS, *canvas.TONES, *canvas.SHAPES):
        assert f"`{word}`" in CANVAS, word
    for op in (*canvas.DOCUMENT_OPS, *canvas.HINT_OPS):
        assert f'{{"op": "{op}",' in CANVAS, op


def test_the_tool_arguments_and_the_refresh_interval_are_the_documented_ones():
    from tools.canvas_edit_tool import CANVAS_EDIT_SCHEMA
    for argument in CANVAS_EDIT_SCHEMA["parameters"]["properties"]:
        assert f"| `{argument}` |" in CANVAS, argument
    assert f'"refresh_seconds": {server.CANVAS_REFRESH_SECONDS}' in CANVAS
    assert f"{canvas_facts.BEAD_TIMEOUT_SECONDS:g} second limit" in CANVAS
