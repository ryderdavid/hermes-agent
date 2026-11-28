"""The API server's history rows carry a UI surface's anchor, and only that kind's metadata."""

from gateway.platforms.api_server import APIServerAdapter


def _row(**extra):
    return {"id": 3, "session_id": "s1", "role": "tool", "content": "ok", "timestamp": 1.0} | extra


def test_ui_surface_row_keeps_its_display_metadata():
    meta = {"surface_id": "s_0123456789ab", "name": "disk", "renderer": "a2ui", "revision": 1,
            "title": "Disk", "status": "ready", "fallback_text": "Disk is fine."}
    out = APIServerAdapter._message_response(_row(display_kind="ui_surface", display_metadata=meta))
    assert out["display_kind"] == "ui_surface"
    assert out["display_metadata"] == meta


def test_other_kinds_do_not_expose_display_metadata():
    out = APIServerAdapter._message_response(
        _row(display_kind="async_delegation_message", display_metadata={"internal": "x"}))
    assert "display_metadata" not in out
    plain = APIServerAdapter._message_response(_row(display_metadata={"internal": "x"}))
    assert "display_metadata" not in plain


def test_ui_surface_row_without_metadata_has_none_to_expose():
    """The phone reads history here and needs the anchor (docs/ui-surfaces.md section 6); a row that
    never got one stays an ordinary row for the client."""
    out = APIServerAdapter._message_response(_row(display_kind="ui_surface"))
    assert "display_metadata" not in out
