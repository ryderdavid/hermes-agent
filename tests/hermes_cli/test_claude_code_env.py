"""A Hermes started from inside a Claude Code session (hermes-agent-3x8).

Claude Code hands its session variables and its ``ANTHROPIC_BASE_URL`` to every child. The Claude
subscription plugin (``claude-subscription-directsdk-experimental``) reads Hermes' ``os.environ`` per
spawn and refuses ``ANTHROPIC_BASE_URL``, so a gateway started from a Claude Code shell could not use
the subscription route at all.
"""
import os

import pytest

from hermes_cli.claude_code_env import scrub_claude_code_session_env
from hermes_cli.env_loader import load_hermes_dotenv

# What a Claude Code desktop session hands its children (names from a live session; values made up).
CLAUDE_CODE_SESSION = {
    "CLAUDECODE": "1",
    "CLAUDE_CODE_ENTRYPOINT": "claude-desktop",
    "CLAUDE_CODE_SESSION_ID": "3f6c0000-0000-4000-8000-000000000000",
    "CLAUDE_CODE_CHILD_SESSION": "1",
    "CLAUDE_CODE_SIMPLE": "1",
    "CLAUDE_CODE_MESSAGING_TOKEN": "session-token",
    "CLAUDE_CODE_SDK_HAS_HOST_AUTH_REFRESH": "1",
    "CLAUDE_AGENT_SDK_VERSION": "0.9.0",
    "CLAUDE_PLUGIN_DATA": "/tmp/plugin-data",
    "CLAUDE_PID": "4242",
    "CLAUDE_EFFORT": "high",
    "ANTHROPIC_BASE_URL": "https://api.anthropic.com",
}
# The owner's own settings, which must survive.
OWNER = {
    "CLAUDE_CONFIG_DIR": "/Users/someone/.claude-work",
    "CLAUDE_CODE_OAUTH_TOKEN": "owner-oauth",
    "CLAUDE_KEY": "custom-provider-key",
    "ANTHROPIC_API_KEY": "owner-api-key",
}


def _subscription_plugin_conflicts(env):
    """The refusal rule of the subscription plugin (0.3.4, ``directsdk.py`` ``Client._run``) for
    Hermes' own environment: API keys are dropped, then these names are refused."""
    conflicts = [key for key in ("ANTHROPIC_BASE_URL",) if env.get(key)]
    conflicts += [key for key in ("CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY")
                  if env.get(key, "").lower() not in ("", "0", "false", "no", "off")]
    return conflicts


@pytest.fixture
def claude_code_shell(monkeypatch):
    for name in list(os.environ):
        if name.startswith(("CLAUDE", "ANTHROPIC")):
            monkeypatch.delenv(name)
    for name, value in {**CLAUDE_CODE_SESSION, **OWNER}.items():
        monkeypatch.setenv(name, value)


def _home(tmp_path, dotenv=""):
    home = tmp_path / "hermes"
    home.mkdir()
    (home / ".env").write_text(dotenv, encoding="utf-8")
    return home


def test_gateway_env_from_claude_code_shell_works_for_subscription_route(tmp_path, claude_code_shell):
    assert _subscription_plugin_conflicts(os.environ) == ["ANTHROPIC_BASE_URL"]  # the 7.1a failure

    load_hermes_dotenv(hermes_home=_home(tmp_path, "SOME_TOKEN=x\n"))

    assert _subscription_plugin_conflicts(os.environ) == []
    for name in CLAUDE_CODE_SESSION:
        assert name not in os.environ, name
    for name, value in OWNER.items():
        assert os.environ.get(name) == value, name


def test_base_url_set_in_profile_env_is_kept_and_refusal_says_how_to_fix(tmp_path, claude_code_shell):
    from agent.api_error_summary import ApiErrorSummaryMixin
    from agent.error_classifier import FailoverReason
    from agent.turn_failure_copy import nonretryable_copy

    load_hermes_dotenv(hermes_home=_home(tmp_path, "ANTHROPIC_BASE_URL=https://relay.example/anthropic\n"))

    assert os.environ["ANTHROPIC_BASE_URL"] == "https://relay.example/anthropic"
    assert "CLAUDECODE" not in os.environ
    conflicts = _subscription_plugin_conflicts(os.environ)
    assert conflicts == ["ANTHROPIC_BASE_URL"]

    refusal = ValueError("OAuth provider refuses conflicting native auth/backend overrides: " + ", ".join(conflicts))
    summary = ApiErrorSummaryMixin._summarize_api_error(refusal)
    assert summary.startswith(str(refusal))
    assert "/.env`" in summary and "restart Hermes" in summary and "API-key route" in summary
    from agent.api_error_summary import _decorate_native_override_refusal
    assert _decorate_native_override_refusal(summary) == summary  # idempotent

    class _Classified:
        reason = FailoverReason.unknown
        is_auth = False

    copy = nonretryable_copy(_Classified(), provider="claude-subscription-directsdk-experimental",
                             model="claude-sonnet-5-5", summary=summary)
    assert "ANTHROPIC_BASE_URL" in copy and "restart Hermes" in copy


def test_owner_base_url_outside_claude_code_is_untouched(monkeypatch):
    monkeypatch.delenv("CLAUDECODE", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_ENTRYPOINT", raising=False)
    env = {"ANTHROPIC_BASE_URL": "https://relay.example/anthropic", "CLAUDE_CODE_SIMPLE": "1", "PATH": "/bin"}

    assert scrub_claude_code_session_env(env) == []
    assert env["ANTHROPIC_BASE_URL"] == "https://relay.example/anthropic"


def test_scrub_keeps_backend_selectors_so_a_real_conflict_is_refused_by_name():
    env = {**CLAUDE_CODE_SESSION, **OWNER, "CLAUDE_CODE_USE_BEDROCK": "1", "PATH": "/bin"}

    dropped = scrub_claude_code_session_env(env)

    assert set(dropped) == set(CLAUDE_CODE_SESSION)
    assert _subscription_plugin_conflicts(env) == ["CLAUDE_CODE_USE_BEDROCK"]
    assert env["PATH"] == "/bin" and env["CLAUDE_CONFIG_DIR"] == OWNER["CLAUDE_CONFIG_DIR"]


def test_entrypoint_alone_marks_a_claude_code_child():
    env = {"CLAUDE_CODE_ENTRYPOINT": "cli", "ANTHROPIC_BASE_URL": "https://api.anthropic.com"}

    assert scrub_claude_code_session_env(env) == ["ANTHROPIC_BASE_URL", "CLAUDE_CODE_ENTRYPOINT"]
    assert env == {}
