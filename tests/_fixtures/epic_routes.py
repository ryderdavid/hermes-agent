"""Test helper: an approved, qualified worker route for epic-run tests that are not about routes.

Bead 6.1 offers a route at kickoff only when ``kanban.run_routes`` approves it, the model is in its
plan, and the board holds a passing qualification record. Tests that start runs through the real
kickoff use this to satisfy that rule for one route.
"""

from __future__ import annotations

from pathlib import Path

CODEX_ROUTE_YAML = (
    "kanban:\n"
    "  run_routes:\n"
    "    codex:\n"
    "      provider: openai-codex\n"
    "      lane: host-tools\n"
    "      adapter: codex_responses\n"
    "      api_mode: codex_responses\n"
    "      approved: true\n"
    "      endpoint: https://chatgpt.com/backend-api/codex\n"
    "      credential_sources: [hermes-auth-store, credential_pool]\n"
    "      plan_models: [gpt-5.5]\n"
    "    claude:\n"
    "      provider: claude-subscription\n"
    "      lane: host-tools\n"
    "      adapter: claude-subscription\n"
    "      approved: true\n"
    "      endpoint: process://claude-subscription\n"
    "      credential_sources: [process]\n"
    "      plan_models: [claude-opus]\n"
)


def append_codex_route(config_path: Path) -> None:
    """Add the approved Codex route to a test ``config.yaml`` (which must not already set ``kanban``)."""
    text = config_path.read_text(encoding="utf-8") if config_path.exists() else ""
    if not text.endswith("\n") and text:
        text += "\n"
    config_path.write_text(text + CODEX_ROUTE_YAML, encoding="utf-8")


def qualify_codex(conn, model: str = "gpt-5.5") -> None:
    """Record passing qualifications for the test routes on this board (Codex, and a Claude route),
    pinned to the adapter versions installed now (bead 6.2 withdraws a route on a mismatch)."""
    from hermes_cli import kanban_epic_routes as registry
    from hermes_cli.kanban_route_versions import installed_versions
    registry.record_qualification(conn, provider="openai-codex", model=model, lane="host-tools",
                                  adapter="codex_responses",
                                  adapter_version=installed_versions("codex_responses").adapter_version, passed=True)
    registry.record_qualification(conn, provider="claude-subscription", model="claude-opus", lane="host-tools",
                                  adapter="claude-subscription",
                                  adapter_version=installed_versions("claude-subscription").adapter_version, passed=True)
