"""``keys.list`` / ``keys.get`` / ``keys.test`` (spec keys-settings tasks 1.1-1.3). The write-only
rule (D5) is checked by scanning every field of every response for the fake key values.

Fake config and fake values; the MCP probe and provider HTTP calls are patched. Nothing leaves
the machine.
"""

from __future__ import annotations

import json
from pathlib import Path

import hermes_yaml as yaml
import httpx
import pytest

from agent import credential_status

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "keys" / "list_example.json"

SECRETS = {
    # Random-looking fakes: no piece of one may collide with a slot or owner name.
    "MCP_FASTMAIL_API_KEY": "zq7c1e9a40pk3m8v2rWXYZ",
    "GH_PAT": "xj4ab12cd34ef56u9t0nQRST",
    "ELEVENLABS_API_KEY": "kw0f9e8d7c6b5ay1h7LMNO",
    "SHORTISH_TOKEN": "qz9876",
}
CONFIG = {
    "mcp_servers": {
        "fastmail": {"url": "https://api.fastmail.test/mcp",
                     "headers": {"Authorization": "Bearer ${MCP_FASTMAIL_API_KEY}"}},
        "github": {"command": "npx", "args": ["server-github"],
                   "env": {"GITHUB_PERSONAL_ACCESS_TOKEN": "${GH_PAT}", "SHORTISH_TOKEN": ""}},
        "notion": {"url": "https://mcp.notion.test/mcp", "auth": "oauth"},
        "linear": {"url": "https://mcp.linear.test/mcp", "headers": {"Authorization": "Bearer ${LINEAR_API_KEY}"}},
    },
    "tts": {"provider": "elevenlabs"},
}


@pytest.fixture
def home(tmp_path, monkeypatch):
    from tui_gateway import server
    home = tmp_path / "hermes"
    home.mkdir()
    (home / "config.yaml").write_text(yaml.safe_dump(CONFIG))
    (home / ".env").write_text("".join(f"{k}={v}\n" for k, v in SECRETS.items()))
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(server, "_hermes_home", home)
    server._drop_cfg_cache()
    credential_status.clear_memory()
    yield home
    credential_status.clear_memory()
    server._drop_cfg_cache()


def _call(method, params=None):
    from tui_gateway import server
    return server.handle_request({"jsonrpc": "2.0", "id": 7, "method": method, "params": params or {}})


def _strings(value, path="$"):
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, dict):
        for k, v in value.items():
            yield path + "." + str(k), str(k)
            yield from _strings(v, f"{path}.{k}")
    elif isinstance(value, list):
        for i, v in enumerate(value):
            yield from _strings(v, f"{path}[{i}]")


def assert_no_secret(reply, secrets=None):
    """Every string field of the response, keys included: no secret value or any 8+ character
    piece of one; a key's last four characters only in a ``last4`` field. ``secrets`` defaults to
    this module's fake values (the write tests pass their own)."""
    values = list((secrets or SECRETS).values())
    pieces = {v[i:i + 8] for v in values for i in range(len(v) - 7)}
    for path, text in _strings(reply):
        for piece in pieces:
            assert piece not in text, f"secret material in {path}"
        for value in values:
            if text == value[-4:] and not path.endswith(".last4"):
                raise AssertionError(f"last four characters outside last4 at {path}")
    raw = json.dumps(reply)
    for value in values:
        assert value not in raw


def assert_no_secret_in_logs(records, secrets=None):
    """Every captured log record (message, arguments and traceback text): no secret material."""
    values = list((secrets or SECRETS).values())
    pieces = {v[i:i + 8] for v in values for i in range(len(v) - 7)}
    for record in records:
        text = record.getMessage() + " " + (record.exc_text or "")
        if record.exc_info and record.exc_info[1] is not None:
            text += " " + repr(record.exc_info[1])
        for piece in pieces:
            assert piece not in text, f"secret material in a log record from {record.name}"


def _slots(reply):
    return {s["id"]: s for s in reply["result"]["slots"]}


def test_list_reports_every_slot_without_values(home):
    reply = _call("keys.list")
    assert "error" not in reply, reply
    assert_no_secret(reply)
    slots = _slots(reply)
    assert set(slots) == {"MCP_FASTMAIL_API_KEY", "GH_PAT", "SHORTISH_TOKEN", "oauth:notion", "LINEAR_API_KEY",
                          "ELEVENLABS_API_KEY"}
    fm = slots["MCP_FASTMAIL_API_KEY"]
    assert (fm["kind"], fm["owner"], fm["owner_kind"], fm["status"], fm["source"], fm["last4"]) == (
        "key", "fastmail", "mcp_server", "set_untested", "dotenv", "WXYZ")
    assert slots["SHORTISH_TOKEN"]["last4"] is None  # too short to show four characters
    assert (slots["LINEAR_API_KEY"]["status"], slots["LINEAR_API_KEY"]["source"]) == ("missing", "missing")
    assert (slots["oauth:notion"]["kind"], slots["oauth:notion"]["status"]) == ("sign_in", "needs_sign_in")
    assert slots["ELEVENLABS_API_KEY"]["owner_kind"] == "provider"


def test_get_one_slot_and_unknown(home):
    reply = _call("keys.get", {"id": "GH_PAT"})
    assert_no_secret(reply)
    assert reply["result"]["slot"]["last4"] == "QRST"
    assert _call("keys.get", {"id": "NOPE"})["error"]["code"] == 4004


def _http_error(code):
    request = httpx.Request("POST", "https://api.fastmail.test/mcp")
    return httpx.HTTPStatusError("refused", request=request, response=httpx.Response(code, request=request))


def test_test_rejected_key_marks_failing(home, monkeypatch):
    import agent.credential_probe as probe

    def refuse(server, cfg):
        raise ExceptionGroup("tg", [_http_error(401)])
    monkeypatch.setattr(probe, "_probe_mcp", refuse)
    reply = _call("keys.test", {"id": "MCP_FASTMAIL_API_KEY"})
    assert_no_secret(reply)
    result = reply["result"]
    assert result["outcome"] == "failing"
    assert (result["slot"]["status"], result["slot"]["last_error_class"]) == ("failing", "http_401")
    assert result["slot"]["last_checked"] is not None
    # keys.list sees the same state afterwards
    assert _slots(_call("keys.list"))["MCP_FASTMAIL_API_KEY"]["status"] == "failing"


def test_test_working_key(home, monkeypatch):
    import agent.credential_probe as probe
    seen = []
    monkeypatch.setattr(probe, "_probe_mcp", lambda server, cfg: seen.append((server, cfg.get("url"))))
    reply = _call("keys.test", {"id": "MCP_FASTMAIL_API_KEY"})
    assert_no_secret(reply)
    assert reply["result"]["outcome"] == "working"
    assert reply["result"]["slot"]["status"] == "working"
    assert seen == [("fastmail", "https://api.fastmail.test/mcp")]


def test_test_unreachable_keeps_status(home, monkeypatch):
    import agent.credential_probe as probe

    def down(server, cfg):
        raise ConnectionError(f"boom {SECRETS['MCP_FASTMAIL_API_KEY']}")  # a message is never echoed
    monkeypatch.setattr(probe, "_probe_mcp", down)
    reply = _call("keys.test", {"id": "MCP_FASTMAIL_API_KEY"})
    assert_no_secret(reply)
    assert reply["result"]["outcome"] == "unreachable"
    assert reply["result"]["slot"]["status"] == "set_untested"


def test_test_missing_and_oauth_never_probe(home, monkeypatch):
    import agent.credential_probe as probe
    monkeypatch.setattr(probe, "_probe_mcp", lambda *a: pytest.fail("must not probe"))
    assert _call("keys.test", {"id": "LINEAR_API_KEY"})["result"]["outcome"] == "missing"
    assert _call("keys.test", {"id": "oauth:notion"})["result"]["outcome"] == "needs_sign_in"


def test_test_provider_key_rejected(home, monkeypatch):
    import agent.credential_probe as probe
    monkeypatch.setenv("ELEVENLABS_API_KEY", SECRETS["ELEVENLABS_API_KEY"])
    sent = []

    def fake_get(url, headers):
        sent.append(url)
        return httpx.Response(401)
    monkeypatch.setattr(probe, "_http_get", fake_get)
    reply = _call("keys.test", {"id": "ELEVENLABS_API_KEY"})
    assert_no_secret(reply)
    assert reply["result"]["outcome"] == "failing"
    assert reply["result"]["slot"]["status"] == "failing"
    assert sent == ["https://api.elevenlabs.io/v1/voices"]


def test_scanner_catches_a_leak():
    """The scan itself works: a response carrying a value fails it."""
    with pytest.raises(AssertionError):
        assert_no_secret({"result": {"slots": [{"note": "x" + SECRETS["GH_PAT"][3:15]}]}})
    with pytest.raises(AssertionError):
        assert_no_secret({"result": {"slot": {"display_name": "WXYZ"}}})


def test_fixture_matches_the_contract():
    """tests/fixtures/keys/list_example.json is what the app mirrors: it must parse as KeysListResult."""
    from tui_gateway.contracts.keys import KeysListResult
    data = json.loads(FIXTURE.read_text())
    parsed = KeysListResult.model_validate(data)
    assert {s.status.value for s in parsed.slots} == {"working", "failing", "missing", "needs_sign_in", "set_untested"}
    assert list(data["slots"][0]) == list(KeysListResult.model_fields["slots"].annotation.__args__[0].model_fields)


def test_log_scanner_catches_a_leak():
    """The log scan itself works: a record whose arguments carry a value fails it."""
    import logging
    record = logging.LogRecord("x", logging.INFO, __file__, 1, "saved %s", (SECRETS["GH_PAT"],), None)
    with pytest.raises(AssertionError):
        assert_no_secret_in_logs([record])
