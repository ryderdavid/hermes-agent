"""Diagnostics lines carry ids and reasons and can never carry content."""

import logging

import pytest

from ui_surfaces import diagnostics


def test_a_line_names_its_event_and_the_fields_given(caplog):
    with caplog.at_level(logging.INFO, logger="ui_surfaces"):
        diagnostics.log("action", session_id="ui-1", surface_id="s_9f2c41a07b3e", name="option_compare",
                        revision=3, action="pick_option", request_id="0b9c2f6e-5d1a", reason="follow_up")

    assert caplog.messages == [
        "ui_surface action session_id=ui-1 surface_id=s_9f2c41a07b3e name=option_compare revision=3 "
        "action=pick_option request_id=0b9c2f6e-5d1a reason=follow_up"]


def test_a_value_that_is_not_an_identifier_is_never_written(caplog):
    with caplog.at_level(logging.INFO, logger="ui_surfaces"):
        diagnostics.log("render_refused", name="Quarterly revenue: $4,200,000", reason="the model wrote <b>this</b>",
                        action='{"password": "hunter2"}', request_id=["not", "a", "string"])

    (line,) = caplog.messages
    assert line == ("ui_surface render_refused name=<redacted> action=<redacted> request_id=<redacted> "
                    "reason=<redacted>")
    for record in caplog.records:
        assert "hunter2" not in str(record.__dict__) and "4,200,000" not in str(record.__dict__)


def test_there_is_no_field_for_content():
    for content_field in ("payload", "context", "fallback_text", "data", "title", "messages", "error"):
        assert content_field not in diagnostics.FIELDS
        with pytest.raises(ValueError):
            diagnostics.log("rendered", **{content_field: "secret"})
