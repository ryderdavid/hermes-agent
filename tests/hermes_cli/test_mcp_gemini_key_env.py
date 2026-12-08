"""GR14 (hermes-agent-m82.9): an MCP server ``env`` never carries the Gemini API key in plain text.

Checked at save time (CLI, dashboard, catalog all go through ``_validate_or_warn``), not at spawn
time, so an entry already in ``config.yaml`` keeps starting. A ``${NAME}`` reference is allowed.
"""

import pytest

SECRET = "AIzaPlainTextGeminiKeyForMcp000000000000"


@pytest.mark.parametrize("name", ["GEMINI_API_KEY", "GOOGLE_API_KEY"])
def test_save_refuses_a_plain_text_gemini_key_in_mcp_env(name, _isolate_hermes_home):
    from hermes_cli.mcp_config import _get_mcp_servers, _save_mcp_server
    from hermes_constants import get_hermes_home

    assert _save_mcp_server("gem", {"command": "npx", "args": ["-y", "pkg"], "env": {name: SECRET}}) is False
    assert "gem" not in _get_mcp_servers()
    config = get_hermes_home() / "config.yaml"
    assert not config.exists() or SECRET not in config.read_text()


def test_save_allows_a_reference_and_other_env(_isolate_hermes_home):
    from hermes_cli.mcp_config import _get_mcp_servers, _save_mcp_server

    env = {"GEMINI_API_KEY": "${GEMINI_API_KEY}", "GOOGLE_API_KEY": "", "OTHER_TOKEN": "x"}
    assert _save_mcp_server("gem", {"command": "npx", "env": env}) is True
    assert _get_mcp_servers()["gem"]["env"] == env


def test_spawn_time_check_leaves_existing_entries_alone():
    from hermes_cli.mcp_security import validate_mcp_server_entry

    assert validate_mcp_server_entry("gem", {"command": "npx", "env": {"GEMINI_API_KEY": SECRET}}) == []


def test_dashboard_add_refuses_a_plain_text_gemini_key(_isolate_hermes_home):
    try:
        from starlette.testclient import TestClient
    except ImportError:
        pytest.skip("fastapi/starlette not installed")
    from hermes_cli.web_server import _SESSION_HEADER_NAME, _SESSION_TOKEN, app

    client = TestClient(app)
    client.headers[_SESSION_HEADER_NAME] = _SESSION_TOKEN
    resp = client.post("/api/mcp/servers",
                       json={"name": "gem", "command": "npx", "env": {"GEMINI_API_KEY": SECRET}})
    assert resp.status_code == 400
    assert "1Password" in resp.text and SECRET not in resp.text
    assert client.get("/api/mcp/servers").json()["servers"] == []
