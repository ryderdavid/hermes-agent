"""A Hermes refresh must not leave Claude Code with a credential record it rejects.

Claude Code gates on the ``user:inference`` scope. On macOS its login normally lives only in the
Keychain; a file written from the token triple alone has no scopes and logs Claude Code out.
"""

from __future__ import annotations

import json

import pytest

from agent import anthropic_credentials as AA

SCOPES = ["user:inference", "user:profile"]
KEYCHAIN = {"claudeAiOauth": {"accessToken": "old-a", "refreshToken": "old-r", "expiresAt": 1,
                              "scopes": SCOPES, "subscriptionType": "max", "rateLimitTier": "t"}}


@pytest.fixture
def cred_path(tmp_path, monkeypatch):
    path = tmp_path / ".credentials.json"
    monkeypatch.setattr(AA, "claude_code_credentials_path", lambda: path)
    monkeypatch.setattr(AA, "_mirror_claude_code_credentials_to_keychain", lambda *a, **k: None)
    monkeypatch.setattr(AA, "_read_claude_code_keychain_payload", lambda: None)
    return path


def _oauth(path):
    return json.loads(path.read_text())["claudeAiOauth"]


def test_with_no_file_the_record_starts_from_the_keychain_item_that_held_the_spent_pair(cred_path, monkeypatch):
    monkeypatch.setattr(AA, "_read_claude_code_keychain_payload", lambda: json.loads(json.dumps(KEYCHAIN)))

    AA._write_claude_code_credentials("new-a", "new-r", 99, spent_refresh_token="old-r")

    assert _oauth(cred_path) == {"accessToken": "new-a", "refreshToken": "new-r", "expiresAt": 99,
                                 "scopes": SCOPES, "subscriptionType": "max", "rateLimitTier": "t"}


def test_a_keychain_item_of_another_login_is_not_copied(cred_path, monkeypatch, caplog):
    monkeypatch.setattr(AA, "_read_claude_code_keychain_payload", lambda: json.loads(json.dumps(KEYCHAIN)))

    with caplog.at_level("WARNING"):
        AA._write_claude_code_credentials("new-a", "new-r", 99, spent_refresh_token="someone-else")

    assert _oauth(cred_path) == {"accessToken": "new-a", "refreshToken": "new-r", "expiresAt": 99}
    assert "carry no scopes" in caplog.text


def test_an_existing_file_keeps_all_its_metadata_and_other_keys(cred_path):
    cred_path.write_text(json.dumps({"other": 1, "claudeAiOauth": {
        "accessToken": "old-a", "refreshToken": "old-r", "expiresAt": 1, "scopes": SCOPES,
        "subscriptionType": "max"}}))

    AA._write_claude_code_credentials("new-a", "new-r", 99, spent_refresh_token="old-r")

    data = json.loads(cred_path.read_text())
    assert data["other"] == 1
    assert data["claudeAiOauth"] == {"accessToken": "new-a", "refreshToken": "new-r", "expiresAt": 99,
                                     "scopes": SCOPES, "subscriptionType": "max"}


def test_scopes_from_the_refresh_response_win(cred_path):
    cred_path.write_text(json.dumps({"claudeAiOauth": {"accessToken": "a", "refreshToken": "r",
                                                       "expiresAt": 1, "scopes": ["old"]}}))

    AA._write_claude_code_credentials("new-a", "new-r", 99, scopes=SCOPES)

    assert _oauth(cred_path)["scopes"] == SCOPES
