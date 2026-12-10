"""GR14 (gemini-chat-routes): the Gemini API key never lands in ``.env`` in plain text.

Route B reads its key only through ``providers.gemini.key_ref`` (1Password Connect), so every
``.env`` writer refuses a value for GEMINI_API_KEY / GOOGLE_API_KEY with a message pointing to
the Gemini settings. Reading, revealing and deleting an existing value still work so the owner
can clean up, and the dashboard stops suggesting the names.
"""

import pytest
from fastapi.testclient import TestClient

import hermes_cli.web_server_messaging as _web_server_messaging
from hermes_cli.config import get_env_path, load_env, save_env_value
from hermes_cli.web_server import _SESSION_TOKEN, app

client = TestClient(app)
HEADERS = {"X-Hermes-Session-Token": _SESSION_TOKEN}
SECRET = "AIzaPLAINTEXTKEYVALUE0123456789abcdef"
NAMES = ("GEMINI_API_KEY", "GOOGLE_API_KEY")


@pytest.fixture(autouse=True)
def _hermetic(monkeypatch):
    monkeypatch.setattr(_web_server_messaging, "_channel_managed_env_keys", lambda: set())
    for name in NAMES:
        monkeypatch.delenv(name, raising=False)


def _env_text() -> str:
    path = get_env_path()
    return path.read_text(encoding="utf-8") if path.exists() else ""


def _seed(name: str) -> None:
    path = get_env_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"OTHER=1\n{name}={SECRET}\n", encoding="utf-8")


@pytest.mark.parametrize("name", NAMES)
def test_dashboard_put_refuses_and_points_to_gemini_settings(name):
    resp = client.put("/api/env", json={"key": name, "value": SECRET}, headers=HEADERS)
    assert resp.status_code == 400
    detail = resp.json()["detail"]
    assert "1Password" in detail and "providers.gemini.key_ref" in detail
    assert SECRET not in detail
    assert SECRET not in _env_text()


@pytest.mark.parametrize("name", NAMES)
def test_save_env_value_refuses_every_writer(name):
    with pytest.raises(ValueError, match="providers.gemini.key_ref"):
        save_env_value(name, SECRET)
    assert SECRET not in _env_text()


def test_config_set_refuses(capsys):
    from hermes_cli.config import set_config_value

    with pytest.raises(SystemExit):
        set_config_value("GEMINI_API_KEY", SECRET)
    assert "providers.gemini.key_ref" in capsys.readouterr().err
    assert SECRET not in _env_text()


def test_model_key_prompt_refuses_before_asking(monkeypatch, capsys):
    from hermes_cli.auth import PROVIDER_REGISTRY
    from hermes_cli import main_provider_setup

    monkeypatch.setattr(main_provider_setup, "_ask", lambda *a, **k: pytest.fail("prompted for a Gemini key"))
    resolved, abort = main_provider_setup._prompt_api_key(PROVIDER_REGISTRY["gemini"], "", provider_id="gemini")
    assert (resolved, abort) == ("", True)
    assert "1Password" in capsys.readouterr().out
    assert SECRET not in _env_text()


@pytest.mark.parametrize("name", NAMES)
def test_existing_value_can_be_read_revealed_and_deleted(name):
    _seed(name)
    assert load_env()[name] == SECRET
    resp = client.post("/api/env/reveal", json={"key": name}, headers=HEADERS)
    assert resp.status_code == 200 and resp.json()["value"] == SECRET

    rows = client.get("/api/env", headers=HEADERS).json()
    assert rows[name]["is_set"] is True
    assert "1Password" in rows[name]["description"]

    resp = client.request("DELETE", "/api/env", json={"key": name}, headers=HEADERS)
    assert resp.status_code == 200
    assert SECRET not in _env_text()
    assert "OTHER=1" in _env_text()


def test_clearing_to_empty_is_allowed():
    # Clearing to an empty value is not a plain-text key and stays allowed.
    _seed("GEMINI_API_KEY")
    save_env_value("GEMINI_API_KEY", "")
    assert SECRET not in _env_text()


def test_dashboard_stops_suggesting_unset_names():
    rows = client.get("/api/env", headers=HEADERS).json()
    for name in NAMES:
        assert name not in rows
    assert "GEMINI_BASE_URL" in rows  # only the key names are withdrawn
