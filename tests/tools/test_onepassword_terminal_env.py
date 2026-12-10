"""Names 1Password manages, and ``MCP_<SERVER>_API_KEY`` bearer tokens, never reach agent shell commands."""

import os
from pathlib import Path

import pytest

from tests.tools._child_env_fixtures import child_env, observe_terminal
from tools.environments import local


@pytest.fixture
def clean_source_records(monkeypatch):
    from hermes_cli import env_loader
    monkeypatch.setattr(env_loader, "_SOURCE_SUPPLIED_BY", {})
    monkeypatch.setattr(env_loader, "_SOURCE_SUPPLIED_NAMES", set())
    monkeypatch.setattr(env_loader, "_SECRET_SOURCES", {})
    return env_loader


def _spawn_observe(child_env, names):
    env = local.LocalEnvironment(cwd=str(child_env), timeout=30)
    try:
        return observe_terminal(env, names)
    finally:
        env.cleanup()


def test_mcp_api_key_names_are_stripped_from_the_terminal(child_env, monkeypatch, clean_source_records):
    monkeypatch.setenv("MCP_FASTMAIL_API_KEY", "fm-secret")
    monkeypatch.setenv("MCP_MY_SERVER_API_KEY", "other-secret")
    monkeypatch.setenv("MCP_SERVER_URL", "https://not-a-secret")
    observed = _spawn_observe(child_env, ["MCP_FASTMAIL_API_KEY", "MCP_MY_SERVER_API_KEY", "MCP_SERVER_URL"])
    assert observed == {"MCP_FASTMAIL_API_KEY": None, "MCP_MY_SERVER_API_KEY": None,
                        "MCP_SERVER_URL": "https://not-a-secret"}


def test_onepassword_supplied_and_mapped_names_are_stripped(child_env, monkeypatch, clean_source_records):
    env_loader = clean_source_records
    env_loader._SOURCE_SUPPLIED_BY.update({"onepassword": {"VAULT_SUPPLIED_TOKEN"},
                                           "command": {"COMMAND_SUPPLIED_VALUE"}})
    home = Path(os.environ["HERMES_HOME"])
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.yaml").write_text(
        "secrets:\n  onepassword:\n    enabled: true\n    env:\n      MAPPED_ONLY_NAME: op://V/I/f\n",
        encoding="utf-8")
    for name in ("VAULT_SUPPLIED_TOKEN", "COMMAND_SUPPLIED_VALUE", "MAPPED_ONLY_NAME", "UNRELATED_VALUE"):
        monkeypatch.setenv(name, "v-" + name)
    observed = _spawn_observe(child_env, ["VAULT_SUPPLIED_TOKEN", "COMMAND_SUPPLIED_VALUE",
                                          "MAPPED_ONLY_NAME", "UNRELATED_VALUE"])
    assert observed == {"VAULT_SUPPLIED_TOKEN": None, "MAPPED_ONLY_NAME": None,
                        "COMMAND_SUPPLIED_VALUE": "v-COMMAND_SUPPLIED_VALUE",
                        "UNRELATED_VALUE": "v-UNRELATED_VALUE"}


def test_tier2_credentialed_children_keep_them(monkeypatch, clean_source_records):
    """Tier 2, like provider keys: a child spawned with ``inherit_credentials`` keeps them."""
    clean_source_records._SOURCE_SUPPLIED_BY["onepassword"] = {"VAULT_SUPPLIED_TOKEN"}
    base = {"VAULT_SUPPLIED_TOKEN": "a", "MCP_FASTMAIL_API_KEY": "b", "PATH": os.environ.get("PATH", "")}
    scrubbed = local.hermes_subprocess_env(inherit_credentials=False, base_env=base)
    assert "VAULT_SUPPLIED_TOKEN" not in scrubbed and "MCP_FASTMAIL_API_KEY" not in scrubbed
    kept = local.hermes_subprocess_env(inherit_credentials=True, base_env=base)
    assert kept["VAULT_SUPPLIED_TOKEN"] == "a" and kept["MCP_FASTMAIL_API_KEY"] == "b"


@pytest.mark.skipif(os.name == "nt", reason="owner-only file modes are POSIX")
def test_connect_applied_name_is_absent_from_a_spawned_terminal(child_env, monkeypatch, clean_source_records):
    """End to end: startup applies a Connect-resolved name into the process env; the agent's shell
    command does not see it, while the gateway process does."""
    from tests.agent.test_onepassword_connect_source import FASTMAIL_VALUE, REF, TOKEN, FakeConnect
    env_loader = clean_source_records
    server = FakeConnect()
    try:
        home = Path(os.environ["HERMES_HOME"])
        home.mkdir(parents=True, exist_ok=True)
        token_file = child_env / "access-token"
        token_file.write_text(TOKEN)
        token_file.chmod(0o600)
        (home / "config.yaml").write_text(
            "secrets:\n  onepassword:\n    enabled: true\n"
            f"    connect_host: {server.url}\n    connect_token_file: {token_file}\n"
            f"    env:\n      FASTMAIL_E2E_TOKEN: \"{REF}\"\n", encoding="utf-8")
        env_loader.reset_secret_source_cache(home)
        env_loader._apply_external_secret_sources(home)
        assert os.environ.get("FASTMAIL_E2E_TOKEN") == FASTMAIL_VALUE
        assert not (home / "op_cache.json").exists()
        assert _spawn_observe(child_env, ["FASTMAIL_E2E_TOKEN"]) == {"FASTMAIL_E2E_TOKEN": None}
    finally:
        env_loader.reset_secret_source_cache(home)
        server.close()
