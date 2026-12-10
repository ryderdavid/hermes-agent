"""docs/ui-surfaces.md is what the app's Studio is coded against: every mock method, event, tool argument,
operation, lint rule, refusal reason and limit this gateway serves is named in its Mock part (tasks 2.10)."""

import re
from pathlib import Path

from tui_gateway import server
from tui_gateway.contracts.registry import EVENTS, METHODS
from ui_surfaces import mock, mock_patch, mock_posters, slop_linter

ROOT = Path(__file__).resolve().parents[2]
DOC = (ROOT / "docs" / "ui-surfaces.md").read_text(encoding="utf-8-sig")
MOCK = DOC[DOC.index("\n# Mock\n"):]


def test_every_mock_method_event_tool_and_capability_is_documented():
    served = [name for name in server._methods if name.startswith("ui.mock.")]
    declared = [name for name in (*METHODS, *EVENTS) if name.startswith("ui.mock.")]
    assert len(served) == 4 and set(served) <= set(declared)
    for name in (*declared, "ui.surface.snapshot", "mock_render", "mock_edit", "ui_mock", "resolved", "removed_mids"):
        assert f"`{name}" in MOCK, name
    assert "| `ui.mock` | renderer `mock`" in DOC


def test_the_tool_arguments_and_operations_are_the_documented_ones():
    from tools.mock_tools import MOCK_EDIT_SCHEMA, MOCK_RENDER_SCHEMA
    for schema in (MOCK_RENDER_SCHEMA, MOCK_EDIT_SCHEMA):
        for argument in schema["parameters"]["properties"]:
            assert f"| `{argument}` |" in MOCK, argument
    for op in mock_patch.OPS:
        assert f'{{"op": "{op}",' in MOCK, op


def test_every_rule_check_pack_and_limit_is_documented():
    for rule in slop_linter.RULES:
        assert f"| `{rule}` |" in MOCK, rule
    for check in ("S1", "S2", "S3"):
        assert f"| `{check}` |" in MOCK
    for pack, floor in mock.PACK_FLOORS.items():
        assert f"`{pack}`" in MOCK and f"{floor:g} (`{pack}`)" in MOCK, pack
    for value in (mock.MAX_FRAGMENT_BYTES, mock.MAX_ELEMENTS, mock.MAX_DEPTH, mock.MAX_TEXT_CHARS,
                  mock_patch.MAX_OPS_PER_BATCH, mock_posters.WIDTH_PX["compact"], mock_posters.HEIGHT_PX):
        assert str(value) in MOCK, value
    for state in mock_posters.STATES:
        assert f"`{state}`" in MOCK


def test_every_refusal_reason_in_the_code_is_documented():
    codes = set()
    for name in ("mock_service.py", "mock_comments.py", "mock_patch.py"):
        text = (ROOT / "ui_surfaces" / name).read_text(encoding="utf-8")
        codes |= set(re.findall(r'(?:MockRefused|CommentRefused|PatchRefused)\("([a-z_]+)"', text))
    codes |= {"local_model", "no_session", "storage_unavailable", "lint_failed", "structural"}
    codes -= {"unknown_surface", "not_waivable", "invalid_reason", "no_refused_attempt", "not_waived",
              "invalid_targets"}  # the owner's methods: listed with them
    for code in codes:
        assert f"`{code}`" in MOCK, code
