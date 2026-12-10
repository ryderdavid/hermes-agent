"""``keys.challenge`` / ``keys.set`` / ``keys.restore_previous`` / ``keys.remove`` /
``keys.move_to_1password`` (spec keys-settings tasks 2.2, 2.3; contract
handoffs/iui-build/keys-write-contract.md).

A fake 1Password Connect server holds the vault; config.yaml and .env live in a temporary home.
The MCP probe and reconnect are patched. Every response and every log record is scanned for the
fake values (D5). Nothing touches a real vault, ~/.hermes or a live gateway.
"""

from __future__ import annotations

import logging
import os
import types
from pathlib import Path

import hermes_yaml as yaml
import httpx
import pytest

from agent import credential_status
from agent import credential_write as cw
from tests.agent.test_onepassword_writer import TOKEN, VAULT_ID, FakeVault
from tests.tui_gateway.test_keys_methods import assert_no_secret, assert_no_secret_in_logs

pytestmark = pytest.mark.skipif(os.name == "nt", reason="owner-only token file modes are POSIX")

SECRETS = {
    "MCP_FASTMAIL_API_KEY": "zq7c1e9a40pk3m8v2rWXYZ",  # in .env
    "GH_PAT": "xj4ab12cd34ef56u9t0nQRST",  # in a hermes item
    "CUSTOM_TOKEN": "cu5t0m9t8k7n6b5v4cMNBV",  # in someone else's item
    "NEW": "nw3e5r7t9y1u2i4o6pASDF",
    "OTHER": "ot1a3s5d7f9g2h4j6kGHJK",
}
NAMES = ("MCP_FASTMAIL_API_KEY", "GH_PAT", "CUSTOM_TOKEN", "LINEAR_API_KEY")


def _server(url, var):
    return {"url": url, "headers": {"Authorization": "Bearer ${" + var + "}"}}


@pytest.fixture
def env(tmp_path, monkeypatch, caplog):
    from hermes_cli import env_loader
    from tui_gateway import server
    caplog.set_level(logging.DEBUG)
    vault = FakeVault()
    gh_item = vault.add_foreign(title="Github key", value=SECRETS["GH_PAT"], tags=("hermes", "GH_PAT"))
    vault.items[gh_item]["fields"].append({"id": "hermes_slot", "label": "hermes_slot", "type": "STRING",
                                           "value": "GH_PAT"})
    custom_item = vault.add_foreign(title="Custom", value=SECRETS["CUSTOM_TOKEN"])
    home = tmp_path / "hermes"
    home.mkdir()
    token = tmp_path / "op-token"
    token.write_text(TOKEN)
    token.chmod(0o600)
    config = {
        "mcp_servers": {
            "fastmail": _server("https://api.fastmail.test/mcp", "MCP_FASTMAIL_API_KEY"),
            "github": _server("https://gh.test/mcp", "GH_PAT"),
            "custom": _server("https://custom.test/mcp", "CUSTOM_TOKEN"),
            "linear": _server("https://mcp.linear.test/mcp", "LINEAR_API_KEY"),
            "notion": {"url": "https://mcp.notion.test/mcp", "auth": "oauth"},
        },
        "secrets": {"onepassword": {
            "enabled": True, "connect_token_file": str(token), "connect_host": vault.url,
            "env": {"GH_PAT": f"op://{VAULT_ID}/{gh_item}/credential",
                    "CUSTOM_TOKEN": f"op://{VAULT_ID}/{custom_item}/credential"}}},
    }
    (home / "config.yaml").write_text(yaml.safe_dump(config))
    (home / ".env").write_text(f"MCP_FASTMAIL_API_KEY={SECRETS['MCP_FASTMAIL_API_KEY']}\nOTHER_SETTING=1\n")
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(server, "_hermes_home", home)
    for name in NAMES:  # restored (absent) at teardown whatever the writes published
        monkeypatch.setenv(name, "x")
        monkeypatch.delenv(name)
    env_loader.reset_secret_source_cache()
    env_loader._SECRET_SOURCE_WRITES_BY_HOME.clear()
    env_loader.publish_source_value(home, "GH_PAT", SECRETS["GH_PAT"])
    env_loader.publish_source_value(home, "CUSTOM_TOKEN", SECRETS["CUSTOM_TOKEN"])
    server._drop_cfg_cache()
    credential_status.clear_memory()
    cw.clear_state()
    state = types.SimpleNamespace(home=home, vault=vault, gh_item=gh_item, custom_item=custom_item,
                                  reconnected=[], probe_ok=True, probed=[])

    def probe(server_name, cfg):
        state.probed.append(server_name)
        if not state.probe_ok:
            request = httpx.Request("POST", cfg["url"])
            raise httpx.HTTPStatusError("refused", request=request, response=httpx.Response(401, request=request))
    import agent.credential_probe as probe_mod
    monkeypatch.setattr(probe_mod, "_probe_mcp", probe)
    monkeypatch.setattr(cw, "_reconnect_mcp", state.reconnected.append)
    yield state
    assert_no_secret_in_logs(caplog.records, SECRETS)
    vault.close()
    cw.clear_state()
    credential_status.clear_memory()
    env_loader.reset_secret_source_cache()
    env_loader._SECRET_SOURCE_WRITES_BY_HOME.clear()
    server._drop_cfg_cache()


def _call(method, params=None):
    from tui_gateway import server
    reply = server.handle_request({"jsonrpc": "2.0", "id": 9, "method": method, "params": params or {}})
    assert_no_secret(reply, SECRETS)
    return reply


def _nonce(slot_id):
    reply = _call("keys.challenge", {"id": slot_id})
    assert set(reply["result"]) == {"nonce", "expires_at"}
    return reply["result"]["nonce"]


def _set(slot_id, value, nonce=None):
    return _call("keys.set", {"id": slot_id, "value": value, "nonce": nonce or _nonce(slot_id)})


def _config(home: Path) -> dict:
    return yaml.safe_load((home / "config.yaml").read_text())


def _mapping(home: Path) -> dict:
    return _config(home)["secrets"]["onepassword"]["env"]


def _reason(reply):
    return reply["error"]["data"]["reason"]


# ── keys.set ──────────────────────────────────────────────────────────────────────────────────

def test_save_a_new_key(env):
    """Spec "Save a new key": item exists, slot mapped, owner reconnects, status from a test."""
    from agent.secret_scope import get_secret
    reply = _set("LINEAR_API_KEY", SECRETS["NEW"])
    assert "error" not in reply, reply
    result = reply["result"]
    assert result["outcome"] == "working"
    slot = result["slot"]
    assert (slot["source"], slot["last4"], slot["status"]) == ("1password", "ASDF", "working")
    created = [i for i in env.vault.items.values() if i["title"] == "hermes_LINEAR_API_KEY"]
    assert len(created) == 1 and created[0]["tags"] == ["hermes", "LINEAR_API_KEY"]
    assert _mapping(env.home)["LINEAR_API_KEY"] == f"op://{VAULT_ID}/{created[0]['id']}/credential"
    assert env.reconnected == ["linear"]
    assert env.probed == ["linear"]
    assert get_secret("LINEAR_API_KEY") == SECRETS["NEW"]  # re-resolved in the running process
    assert "LINEAR_API_KEY" not in (env.home / ".env").read_text()  # never written to .env


def test_replace_a_hermes_key_then_restore_previous(env):
    env.probe_ok = False
    reply = _set("GH_PAT", SECRETS["NEW"])
    assert reply["result"]["outcome"] == "failing"
    assert reply["result"]["slot"]["last4"] == "ASDF"
    assert env.vault.value(env.gh_item) == SECRETS["NEW"]
    assert _mapping(env.home)["GH_PAT"].endswith(f"/{env.gh_item}/credential")  # same item, same mapping

    env.probe_ok = True
    restored = _call("keys.restore_previous", {"id": "GH_PAT", "nonce": _nonce("GH_PAT")})
    assert "error" not in restored, restored
    assert restored["result"]["outcome"] == "working"
    assert restored["result"]["slot"]["last4"] == "QRST"
    assert env.vault.value(env.gh_item) == SECRETS["GH_PAT"]
    assert env.reconnected == ["github", "github"]
    again = _call("keys.restore_previous", {"id": "GH_PAT", "nonce": _nonce("GH_PAT")})
    assert _reason(again) == "nothing_to_restore"


def test_restore_previous_only_within_ten_minutes(env, monkeypatch):
    assert "error" not in _set("GH_PAT", SECRETS["NEW"])
    nonce = _nonce("GH_PAT")
    real = cw.time.time
    monkeypatch.setattr(cw, "time", types.SimpleNamespace(time=lambda: real() + 30))
    late = cw._replaced[(str(env.home), "GH_PAT")]
    cw._replaced[(str(env.home), "GH_PAT")] = (late[0], late[1] - cw.RESTORE_WINDOW, late[2])
    assert _reason(_call("keys.restore_previous", {"id": "GH_PAT", "nonce": nonce})) == "nothing_to_restore"
    assert env.vault.value(env.gh_item) == SECRETS["NEW"]


def test_restore_previous_after_adding_a_new_key_has_nothing(env):
    assert "error" not in _set("LINEAR_API_KEY", SECRETS["NEW"])
    assert _reason(_call("keys.restore_previous", {"id": "LINEAR_API_KEY",
                                                   "nonce": _nonce("LINEAR_API_KEY")})) == "nothing_to_restore"


def test_reused_nonce_stores_nothing(env):
    """Spec "Reused nonce": refused and nothing stored."""
    nonce = _nonce("LINEAR_API_KEY")
    assert "error" not in _set("LINEAR_API_KEY", SECRETS["NEW"], nonce)
    items, config = dict(env.vault.items), (env.home / "config.yaml").read_text()
    reply = _set("LINEAR_API_KEY", SECRETS["OTHER"], nonce)
    assert _reason(reply) == "nonce_invalid"
    assert dict(env.vault.items) == items and (env.home / "config.yaml").read_text() == config
    assert all(SECRETS["OTHER"] not in str(i) for i in env.vault.items.values())


def test_expired_nonce_stores_nothing(env, monkeypatch):
    nonce = _nonce("LINEAR_API_KEY")
    real = cw.time.time
    monkeypatch.setattr(cw, "time", types.SimpleNamespace(time=lambda: real() + cw.NONCE_TTL + 1))
    calls = len(env.vault.calls)
    assert _reason(_set("LINEAR_API_KEY", SECRETS["NEW"], nonce)) == "nonce_expired"
    assert len(env.vault.calls) == calls  # Connect never contacted
    assert "LINEAR_API_KEY" not in _mapping(env.home)


def test_nonce_for_another_slot_or_none_is_invalid(env):
    other = _nonce("GH_PAT")
    assert _reason(_set("LINEAR_API_KEY", SECRETS["NEW"], other)) == "nonce_invalid"
    reply = _call("keys.set", {"id": "LINEAR_API_KEY", "value": SECRETS["NEW"]})
    assert _reason(reply) == "nonce_invalid"
    assert _reason(_call("keys.move_to_1password", {"id": "MCP_FASTMAIL_API_KEY", "nonce": "made-up"})) == "nonce_invalid"


def test_partial_failure_deletes_the_new_item(env, monkeypatch):
    """Spec "Partial failure": the item is created, mapping fails, the item is deleted and the slot
    keeps its previous state."""
    from tui_gateway import server
    before = _call("keys.get", {"id": "LINEAR_API_KEY"})["result"]["slot"]

    def broken(updates):
        raise OSError("disk full")
    monkeypatch.setattr(server, "_write_config_keys", broken)
    reply = _set("LINEAR_API_KEY", SECRETS["NEW"])
    assert _reason(reply) == "write_failed"
    assert reply["error"]["code"] == 5421
    assert [m for m, _ in env.vault.calls].count("POST") == 1
    assert [m for m, _ in env.vault.calls].count("DELETE") == 1
    assert [i["title"] for i in env.vault.items.values()] == ["Github key", "Custom"]
    assert "LINEAR_API_KEY" not in _mapping(env.home)
    assert _call("keys.get", {"id": "LINEAR_API_KEY"})["result"]["slot"] == before
    assert env.reconnected == []


def test_replace_rolls_back_when_the_read_back_fails(env, monkeypatch):
    from agent.onepassword_writer import ItemWriter

    def unreadable(self, item_id):
        raise cw.KeyWriteRefused("write_failed", "x")
    monkeypatch.setattr(ItemWriter, "read", unreadable)
    assert _reason(_set("GH_PAT", SECRETS["NEW"])) == "write_failed"
    assert env.vault.value(env.gh_item) == SECRETS["GH_PAT"]


def test_connect_down_is_write_failed(env):
    env.vault.fail["POST"] = 503
    assert _reason(_set("LINEAR_API_KEY", SECRETS["NEW"])) == "write_failed"
    assert "LINEAR_API_KEY" not in _mapping(env.home)


def _hermes_items(env, slot_id):
    return {i: it for i, it in env.vault.items.items() if slot_id in (it.get("tags") or [])}


def test_replace_on_someone_elses_item_remaps_to_a_new_hermes_item(env):
    """The old item is left byte-identical; a new hermes item holds the key and the slot points to it."""
    import copy
    from agent.secret_scope import get_secret
    before = copy.deepcopy(env.vault.items[env.custom_item])
    reply = _set("CUSTOM_TOKEN", SECRETS["NEW"])
    assert "error" not in reply, reply
    assert reply["result"]["outcome"] == "working"
    assert reply["result"]["slot"]["last4"] == "ASDF"
    assert env.vault.items[env.custom_item] == before
    assert ("PUT", f"/v1/vaults/{VAULT_ID}/items/{env.custom_item}") not in env.vault.calls
    new = _hermes_items(env, "CUSTOM_TOKEN")
    assert len(new) == 1
    (new_id, item), = new.items()
    assert item["tags"] == ["hermes", "CUSTOM_TOKEN"] and env.vault.value(new_id) == SECRETS["NEW"]
    assert _mapping(env.home)["CUSTOM_TOKEN"] == f"op://{VAULT_ID}/{new_id}/credential"
    assert get_secret("CUSTOM_TOKEN") == SECRETS["NEW"]
    assert env.reconnected == ["custom"]


def test_restore_after_a_remap_maps_back_to_the_old_item(env):
    import copy
    from agent.secret_scope import get_secret
    old_ref = _mapping(env.home)["CUSTOM_TOKEN"]
    before = copy.deepcopy(env.vault.items[env.custom_item])
    env.probe_ok = False
    assert _set("CUSTOM_TOKEN", SECRETS["NEW"])["result"]["outcome"] == "failing"
    (new_id,) = _hermes_items(env, "CUSTOM_TOKEN")
    env.probe_ok = True
    reply = _call("keys.restore_previous", {"id": "CUSTOM_TOKEN", "nonce": _nonce("CUSTOM_TOKEN")})
    assert "error" not in reply, reply
    assert reply["result"]["outcome"] == "working"
    assert reply["result"]["slot"]["last4"] == "MNBV"
    assert _mapping(env.home)["CUSTOM_TOKEN"] == old_ref
    assert new_id not in env.vault.items
    assert env.vault.items[env.custom_item] == before
    assert get_secret("CUSTOM_TOKEN") == SECRETS["CUSTOM_TOKEN"]
    assert env.reconnected == ["custom", "custom"]
    again = _call("keys.restore_previous", {"id": "CUSTOM_TOKEN", "nonce": _nonce("CUSTOM_TOKEN")})
    assert _reason(again) == "nothing_to_restore"


def test_restore_after_a_remap_keeps_the_new_item_when_the_remap_back_fails(env, monkeypatch):
    from tui_gateway import server
    assert "error" not in _set("CUSTOM_TOKEN", SECRETS["NEW"])
    (new_id,) = _hermes_items(env, "CUSTOM_TOKEN")
    new_ref = _mapping(env.home)["CUSTOM_TOKEN"]

    def broken(updates):
        raise OSError("disk full")
    monkeypatch.setattr(server, "_write_config_keys", broken)
    reply = _call("keys.restore_previous", {"id": "CUSTOM_TOKEN", "nonce": _nonce("CUSTOM_TOKEN")})
    assert _reason(reply) == "write_failed"
    assert new_id in env.vault.items
    assert _mapping(env.home)["CUSTOM_TOKEN"] == new_ref


def test_remap_rolls_back_when_the_config_write_fails(env, monkeypatch):
    import copy
    from tui_gateway import server
    old_ref = _mapping(env.home)["CUSTOM_TOKEN"]
    before = copy.deepcopy(env.vault.items[env.custom_item])

    def broken(updates):
        raise OSError("disk full")
    monkeypatch.setattr(server, "_write_config_keys", broken)
    reply = _set("CUSTOM_TOKEN", SECRETS["NEW"])
    assert _reason(reply) == "write_failed"
    assert _hermes_items(env, "CUSTOM_TOKEN") == {}
    assert [m for m, _ in env.vault.calls].count("DELETE") == 1
    assert _mapping(env.home)["CUSTOM_TOKEN"] == old_ref
    assert env.vault.items[env.custom_item] == before
    assert env.reconnected == []
    assert _reason(_call("keys.restore_previous", {"id": "CUSTOM_TOKEN",
                                                   "nonce": _nonce("CUSTOM_TOKEN")})) == "nothing_to_restore"


def test_sign_in_slot_has_no_key(env):
    assert _reason(_set("oauth:notion", SECRETS["NEW"])) == "not_a_key"


def test_unknown_id_everywhere(env):
    for method, params in (("keys.challenge", {}), ("keys.set", {"value": "v", "nonce": "n"}),
                           ("keys.restore_previous", {"nonce": "n"}), ("keys.remove", {}),
                           ("keys.move_to_1password", {"nonce": "n"})):
        assert _call(method, {"id": "NOPE", **params})["error"]["code"] == 4004


# ── keys.remove ───────────────────────────────────────────────────────────────────────────────

def test_remove_unmaps_and_keeps_the_item(env):
    """Spec "Remove a key": mapping removed, owner reconnects without it, item kept, slot missing."""
    from agent.secret_scope import get_secret
    reply = _call("keys.remove", {"id": "GH_PAT"})
    assert "error" not in reply, reply
    assert reply["result"]["slot"]["status"] == "missing"
    assert reply["result"]["slot"]["source"] == "missing"
    assert "GH_PAT" not in _mapping(env.home)
    assert env.vault.value(env.gh_item) == SECRETS["GH_PAT"]
    assert env.reconnected == ["github"]
    assert not get_secret("GH_PAT")
    assert "DELETE" not in [m for m, _ in env.vault.calls]


# ── keys.move_to_1password ────────────────────────────────────────────────────────────────────

def test_move_to_1password(env):
    from agent.secret_scope import get_secret
    reply = _call("keys.move_to_1password", {"id": "MCP_FASTMAIL_API_KEY", "nonce": _nonce("MCP_FASTMAIL_API_KEY")})
    assert "error" not in reply, reply
    result = reply["result"]
    assert result["outcome"] == "moved"
    assert (result["slot"]["source"], result["slot"]["last4"]) == ("1password", "WXYZ")
    dotenv = (env.home / ".env").read_text()
    assert "MCP_FASTMAIL_API_KEY" not in dotenv and "OTHER_SETTING=1" in dotenv
    ref = _mapping(env.home)["MCP_FASTMAIL_API_KEY"]
    item_id = ref.split("/")[3]
    assert env.vault.value(item_id) == SECRETS["MCP_FASTMAIL_API_KEY"]
    assert get_secret("MCP_FASTMAIL_API_KEY") == SECRETS["MCP_FASTMAIL_API_KEY"]
    assert env.probed == ["fastmail"]


def test_move_fails_the_check_keeps_dotenv(env):
    """Spec "Move fails the check": .env kept, mapping removed, the page says the move was undone."""
    env.probe_ok = False
    dotenv = (env.home / ".env").read_text()
    reply = _call("keys.move_to_1password", {"id": "MCP_FASTMAIL_API_KEY", "nonce": _nonce("MCP_FASTMAIL_API_KEY")})
    assert "error" not in reply, reply
    result = reply["result"]
    assert result["outcome"] == "undone"
    assert "undone" in result["message"]
    assert (env.home / ".env").read_text() == dotenv
    assert "MCP_FASTMAIL_API_KEY" not in _mapping(env.home)
    assert result["slot"]["source"] == "dotenv"
    assert [i["title"] for i in env.vault.items.values()] == ["Github key", "Custom"]  # copy deleted


def test_move_only_for_dotenv_keys(env):
    reply = _call("keys.move_to_1password", {"id": "GH_PAT", "nonce": _nonce("GH_PAT")})
    assert _reason(reply) == "not_in_dotenv"


def test_write_contracts_validate():
    """Results match tui_gateway/contracts/keys.py (what the app mirrors)."""
    from tui_gateway.contracts.keys import KeysChallengeResult, KeysMoveResult, KeysWriteResult
    slot = {"id": "A", "display_name": "A key", "owner": "a", "owner_kind": "mcp_server", "kind": "key",
            "status": "working"}
    KeysChallengeResult.model_validate({"nonce": "n", "expires_at": 1.0})
    KeysWriteResult.model_validate({"slot": slot, "outcome": "set_untested"})
    KeysMoveResult.model_validate({"slot": slot, "outcome": "undone", "message": "m"})


# ── Connect sync lag and retries (hermes-agent-m6e.7) ─────────────────────────────────────────

@pytest.fixture
def slept(monkeypatch):
    import agent.onepassword_writer as writer_mod
    delays: list[float] = []
    monkeypatch.setattr(writer_mod, "_sleep", delays.append, raising=False)
    return delays


def _move():
    return _call("keys.move_to_1password", {"id": "MCP_FASTMAIL_API_KEY", "nonce": _nonce("MCP_FASTMAIL_API_KEY")})


def _warnings(caplog):
    return [r.getMessage() for r in caplog.records if r.name == "agent.credential_write" and r.levelno >= logging.WARNING]


def test_move_waits_for_connect_to_show_the_new_item(env, slept):
    """The live failure: Connect 404s a just-created item for a moment. The move now succeeds."""
    env.vault.hide_new = 3
    reply = _move()
    assert "error" not in reply, reply
    assert reply["result"]["outcome"] == "moved"
    assert len(_hermes_items(env, "MCP_FASTMAIL_API_KEY")) == 1
    assert 0 < sum(slept) <= 5.0


def test_move_read_failure_is_logged_and_rolled_back(env, slept, caplog):
    """Read never succeeds within the window: the first failure is logged (step, class, kind), the
    rollback waits for the item and deletes it, and .env is kept."""
    dotenv = (env.home / ".env").read_text()
    env.vault.hide_new = 7  # every read attempt (7) 404s, then the item shows
    reply = _move()
    assert _reason(reply) == "write_failed" and reply["error"]["code"] == 5421
    assert _hermes_items(env, "MCP_FASTMAIL_API_KEY") == {}
    assert "MCP_FASTMAIL_API_KEY" not in _mapping(env.home)
    assert (env.home / ".env").read_text() == dotenv
    warnings = _warnings(caplog)
    assert any("move for MCP_FASTMAIL_API_KEY failed at read (ConnectError kind=not_found)" in w for w in warnings)
    assert not any("incomplete" in w for w in warnings)


def test_incomplete_rollback_names_its_step(env, slept, caplog):
    env.vault.hide_new = 1000
    assert _reason(_move()) == "write_failed"
    warnings = _warnings(caplog)
    assert any("failed at read (ConnectError kind=not_found)" in w for w in warnings)
    assert any("rollback for MCP_FASTMAIL_API_KEY incomplete at delete (ConnectError kind=not_found)" in w
               for w in warnings)


def test_move_failure_at_write_mapping_is_logged(env, slept, caplog, monkeypatch):
    from tui_gateway import server

    def broken(updates):
        raise OSError("disk full")
    monkeypatch.setattr(server, "_write_config_keys", broken)
    assert _reason(_move()) == "write_failed"
    assert any("failed at write_mapping (OSError)" in w for w in _warnings(caplog))
    assert _hermes_items(env, "MCP_FASTMAIL_API_KEY") == {}


def test_move_retry_reuses_the_item_a_failed_move_left(env, slept):
    """A stray hermes item for the slot (left by an incomplete rollback) is reused, not duplicated."""
    stray = env.vault.add_foreign(title="Fastmail key", value=SECRETS["OTHER"],
                                  tags=("hermes", "MCP_FASTMAIL_API_KEY"))
    env.vault.items[stray]["fields"].append({"id": "hermes_slot", "label": "hermes_slot", "type": "STRING",
                                             "value": "MCP_FASTMAIL_API_KEY"})
    reply = _move()
    assert "error" not in reply, reply
    assert reply["result"]["outcome"] == "moved"
    assert "POST" not in [m for m, _ in env.vault.calls]
    assert list(_hermes_items(env, "MCP_FASTMAIL_API_KEY")) == [stray]
    assert env.vault.value(stray) == SECRETS["MCP_FASTMAIL_API_KEY"]
    assert env.vault.value(stray, "previous_credential") is None
    assert env.vault.items[stray]["title"] == "hermes_MCP_FASTMAIL_API_KEY"  # was "Fastmail key"
    assert _mapping(env.home)["MCP_FASTMAIL_API_KEY"] == f"op://{VAULT_ID}/{stray}/credential"


def test_set_reuses_a_stray_item_for_the_slot(env, slept):
    stray = env.vault.add_foreign(title="Linear key", value=SECRETS["OTHER"], tags=("hermes", "LINEAR_API_KEY"))
    env.vault.items[stray]["fields"].append({"id": "hermes_slot", "label": "hermes_slot", "type": "STRING",
                                             "value": "LINEAR_API_KEY"})
    reply = _set("LINEAR_API_KEY", SECRETS["NEW"])
    assert "error" not in reply, reply
    assert "POST" not in [m for m, _ in env.vault.calls]
    assert _mapping(env.home)["LINEAR_API_KEY"] == f"op://{VAULT_ID}/{stray}/credential"
    assert env.vault.value(stray) == SECRETS["NEW"]


def test_move_retry_with_two_strays_reuses_one_and_creates_none(env, slept):
    ids = []
    for created_at in ("2026-12-09T00:49:25Z", "2026-12-09T00:58:17Z"):
        stray = env.vault.add_foreign(title="Fastmail key", value=SECRETS["OTHER"],
                                      tags=("hermes", "MCP_FASTMAIL_API_KEY"))
        env.vault.items[stray]["fields"].append({"id": "hermes_slot", "label": "hermes_slot", "type": "STRING",
                                                 "value": "MCP_FASTMAIL_API_KEY"})
        env.vault.items[stray]["createdAt"] = created_at
        ids.append(stray)
    reply = _move()
    assert "error" not in reply, reply
    assert "POST" not in [m for m, _ in env.vault.calls]
    assert len(_hermes_items(env, "MCP_FASTMAIL_API_KEY")) == 2
    assert _mapping(env.home)["MCP_FASTMAIL_API_KEY"] == f"op://{VAULT_ID}/{ids[1]}/credential"
