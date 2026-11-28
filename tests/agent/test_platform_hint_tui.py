"""File delivery in the ``tui`` platform hint.

``tui`` is the platform of the Ink TUI and of every session opened over the
tui_gateway socket (the Android app, the dashboard). Both render a whole-line
``MEDIA:`` tag: the Ink markdown renderer as a file link, the app as an inline
image or HTML preview card. A hint telling the model the tag prints as literal
text makes it send dead plain paths instead of cards.
"""

from types import SimpleNamespace
from unittest.mock import patch

from agent.system_prompt import build_system_prompt_parts


def _tui_stable_prompt(monkeypatch):
    monkeypatch.delenv("HERMES_DESKTOP", raising=False)
    monkeypatch.delenv("HERMES_DESKTOP_TERMINAL", raising=False)
    agent = SimpleNamespace(
        load_soul_identity=False,
        skip_context_files=False,
        valid_tool_names=[],
        _task_completion_guidance=False,
        _tool_use_enforcement=False,
        _environment_probe=False,
        _kanban_worker_guidance="",
        _memory_store=None,
        _memory_manager=None,
        _platform_hint_overrides={},
        model="",
        provider="",
        pass_session_id=False,
        session_id="",
        platform="tui",
    )
    with (
        patch("agent.prompt_builder.load_soul_md", return_value=""),
        patch("agent.prompt_builder.build_environment_hints", return_value=""),
        patch("agent.prompt_builder.build_context_files_prompt", return_value=""),
    ):
        return build_system_prompt_parts(agent)["stable"]


def test_tui_prompt_teaches_whole_line_media_delivery(monkeypatch):
    stable = _tui_stable_prompt(monkeypatch)
    assert "MEDIA:/absolute/path alone on its own line" in stable
    assert "HTML file" in stable


def test_tui_prompt_does_not_claim_media_is_literal_text(monkeypatch):
    stable = _tui_stable_prompt(monkeypatch)
    assert "NOT intercepted" not in stable
    assert "print as literal text" not in stable
