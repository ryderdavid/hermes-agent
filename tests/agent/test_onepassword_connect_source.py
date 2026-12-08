"""1Password secret source in Connect mode (``secrets.onepassword.connect_token_file``).

Connect is a fake server on 127.0.0.1; the ``op`` CLI is never run (both subprocess entry points
fail the test if called) and nothing may be cached on disk.
"""

from __future__ import annotations

import json
import os
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

from agent import onepassword_connect
from agent.onepassword_connect import ConnectError, read_token_file
from agent.secret_sources import base as src_base
from agent.secret_sources import onepassword as op
from agent.secret_sources.base import ErrorKind

VAULT_ID = "alpjhqflamutqf2qksgdvhi54a"
ITEM_ID = "cas3ugs2tpgoaw575prsyefegi"
TOKEN = "connect-token-under-test"
FASTMAIL_VALUE = "fastmail-secret-value-123"
REF = f"op://HomeAgentic/{ITEM_ID}/credential"

pytestmark = pytest.mark.skipif(os.name == "nt", reason="owner-only file modes are POSIX")


class FakeConnect:
    """One vault, one item with a ``credential`` field. ``status`` forces every reply's HTTP status."""

    def __init__(self):
        self.status = None
        self.requests = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, status, body):
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                outer.requests += 1
                if outer.status:
                    return self._send(outer.status, {"message": "forced"})
                if self.headers.get("Authorization") != f"Bearer {TOKEN}":
                    return self._send(401, {"message": "unauthorized"})
                url = urlparse(self.path)
                if url.path == "/v1/vaults":
                    ok = parse_qs(url.query).get("filter") == ['name eq "HomeAgentic"']
                    return self._send(200, [{"id": VAULT_ID, "name": "HomeAgentic"}] if ok else [])
                if url.path == f"/v1/vaults/{VAULT_ID}/items/{ITEM_ID}":
                    return self._send(200, {"id": ITEM_ID, "title": "Fastmail MCP", "fields": [
                        {"id": "credential", "label": "credential", "value": FASTMAIL_VALUE}]})
                return self._send(404, {"message": "not found"})

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def connect():
    server = FakeConnect()
    yield server
    server.close()


@pytest.fixture
def token_file(tmp_path):
    path = tmp_path / "op-connect" / "access-token"
    path.parent.mkdir()
    path.write_text(TOKEN + "\n", encoding="utf-8")
    path.chmod(0o600)
    return path


@pytest.fixture(autouse=True)
def no_op_cli(monkeypatch):
    """Connect mode must never shell out to ``op``."""
    def boom(*args, **kwargs):
        raise AssertionError(f"op CLI was invoked: {args!r}")

    monkeypatch.setattr(op, "run_cli", boom)
    monkeypatch.setattr(src_base.subprocess, "run", boom)
    monkeypatch.setattr(op, "find_op", lambda *a, **k: (_ for _ in ()).throw(AssertionError("looked for op")))
    for key in ("OP_CONNECT_HOST", "OP_CONNECT_TOKEN", "OP_SERVICE_ACCOUNT_TOKEN"):
        monkeypatch.delenv(key, raising=False)
    op.clear_caches()
    yield
    op.clear_caches()


def _cfg(connect, token_file, **extra):
    return {"enabled": True, "connect_host": connect.url, "connect_token_file": str(token_file),
            "env": {"MCP_FASTMAIL_API_KEY": REF}, **extra}


# --- token file ---------------------------------------------------------------


@pytest.mark.parametrize("mode", [0o640, 0o604, 0o660, 0o644])
def test_token_file_with_group_or_world_bits_is_refused(token_file, mode):
    token_file.chmod(mode)
    with pytest.raises(ConnectError) as caught:
        read_token_file(token_file)
    assert caught.value.kind == "insecure_token_file"
    assert "owner-only" in str(caught.value)
    assert TOKEN not in str(caught.value)


def test_token_file_owner_only_is_read_and_stripped(token_file):
    assert read_token_file(str(token_file)) == TOKEN


def test_missing_or_empty_token_file_says_what_failed(tmp_path):
    with pytest.raises(ConnectError, match="does not exist"):
        read_token_file(tmp_path / "nope")
    empty = tmp_path / "empty"
    empty.write_text("")
    empty.chmod(0o600)
    with pytest.raises(ConnectError, match="is empty"):
        read_token_file(empty)


# --- source fetch ---------------------------------------------------------------


def test_connect_mode_resolves_without_op_cli_or_cache(connect, token_file, tmp_path):
    home = tmp_path / "hermes"
    home.mkdir()
    result = op.OnePasswordSource().fetch(_cfg(connect, token_file), home)
    assert result.ok, result.error
    assert result.secrets == {"MCP_FASTMAIL_API_KEY": FASTMAIL_VALUE}
    assert not (home / "op_cache.json").exists()
    assert not list(home.rglob("*cache*"))
    assert len(op._CACHE) == 0  # nothing kept in memory either
    # a second fetch asks Connect again: nothing was cached
    before = connect.requests
    op.OnePasswordSource().fetch(_cfg(connect, token_file), home)
    assert connect.requests > before


def test_insecure_token_file_fails_the_fetch_without_contacting_connect(connect, token_file, tmp_path):
    token_file.chmod(0o640)
    result = op.OnePasswordSource().fetch(_cfg(connect, token_file), tmp_path)
    assert not result.ok
    assert result.error_kind == ErrorKind.NOT_CONFIGURED
    assert "owner-only" in result.error and TOKEN not in result.error
    assert connect.requests == 0
    assert "chmod 600" in op.OnePasswordSource().remediation(result.error_kind, _cfg(connect, token_file))


def test_refused_token_is_auth_failed_and_never_echoed(connect, token_file, tmp_path):
    connect.status = 401
    result = op.OnePasswordSource().fetch(_cfg(connect, token_file), tmp_path)
    assert result.error_kind == ErrorKind.AUTH_FAILED
    assert TOKEN not in result.error and FASTMAIL_VALUE not in result.error


def test_missing_field_is_a_warning_and_other_names_still_resolve(connect, token_file, tmp_path):
    cfg = _cfg(connect, token_file)
    cfg["env"]["OTHER_API_KEY"] = f"op://HomeAgentic/{ITEM_ID}/nosuchfield"
    result = op.OnePasswordSource().fetch(cfg, tmp_path)
    assert result.ok
    assert result.secrets == {"MCP_FASTMAIL_API_KEY": FASTMAIL_VALUE}
    assert any(w.startswith("OTHER_API_KEY:") for w in result.warnings)
    assert not any(FASTMAIL_VALUE in w or TOKEN in w for w in result.warnings)


@pytest.mark.parametrize("failure", ["unauthorized", "unreachable", "insecure"])
def test_failed_fetch_keeps_the_existing_value(connect, token_file, tmp_path, failure):
    from agent.secret_sources.registry import apply_all

    cfg = _cfg(connect, token_file)
    if failure == "unauthorized":
        connect.status = 401
    elif failure == "unreachable":
        cfg["connect_host"] = "http://127.0.0.1:9"  # discard port: nothing listens
    else:
        token_file.chmod(0o604)
    env = {"MCP_FASTMAIL_API_KEY": "old-value-from-dotenv"}
    report = apply_all({"onepassword": cfg}, tmp_path, environ=env)
    assert env == {"MCP_FASTMAIL_API_KEY": "old-value-from-dotenv"}
    assert report.sources and report.sources[0].result.error


def test_apply_all_overrides_dotenv_value_on_success(connect, token_file, tmp_path):
    from agent.secret_sources.registry import apply_all

    env = {"MCP_FASTMAIL_API_KEY": "old-value-from-dotenv"}
    report = apply_all({"onepassword": _cfg(connect, token_file)}, tmp_path, environ=env)
    assert env["MCP_FASTMAIL_API_KEY"] == FASTMAIL_VALUE
    assert report.provenance["MCP_FASTMAIL_API_KEY"].source == "onepassword"
    assert not (tmp_path / "op_cache.json").exists()


def test_values_and_token_never_logged(connect, token_file, tmp_path, caplog):
    import logging
    caplog.set_level(logging.DEBUG)
    op.OnePasswordSource().fetch(_cfg(connect, token_file), tmp_path)
    connect.status = 500
    op.OnePasswordSource().fetch(_cfg(connect, token_file), tmp_path)
    assert FASTMAIL_VALUE not in caplog.text and TOKEN not in caplog.text


def test_apply_onepassword_secrets_connect_mode(connect, token_file, monkeypatch):
    monkeypatch.delenv("MCP_FASTMAIL_API_KEY", raising=False)
    result = op.apply_onepassword_secrets(enabled=True, env={"MCP_FASTMAIL_API_KEY": REF},
                                          connect_token_file=str(token_file), connect_host=connect.url)
    assert result.ok and result.applied == ["MCP_FASTMAIL_API_KEY"]
    assert os.environ["MCP_FASTMAIL_API_KEY"] == FASTMAIL_VALUE


# --- Gemini route can use the token file ---------------------------------------


def test_gemini_route_reads_connect_token_from_file(connect, token_file, monkeypatch):
    from agent import gemini_route

    cfg = {"secrets": {"onepassword": {"connect_host": connect.url, "connect_token_file": str(token_file)}}}
    monkeypatch.setattr(gemini_route, "_load_config", lambda: cfg)
    monkeypatch.setattr("agent.secret_scope.get_secret", lambda name, default=None: default)
    assert gemini_route.connect_credentials() == (connect.url, TOKEN)
    token_file.chmod(0o644)
    with pytest.raises(ConnectError, match="owner-only"):
        gemini_route.connect_credentials()


def test_gemini_route_env_token_still_wins(token_file, monkeypatch):
    from agent import gemini_route

    cfg = {"secrets": {"onepassword": {"connect_token_file": str(token_file)}}}
    monkeypatch.setattr(gemini_route, "_load_config", lambda: cfg)
    values = {"OP_CONNECT_HOST": "http://h", "OP_CONNECT_TOKEN": "env-token"}
    monkeypatch.setattr("agent.secret_scope.get_secret", lambda name, default=None: values.get(name, default))
    assert gemini_route.connect_credentials() == ("http://h", "env-token")


# --- `hermes secrets onepassword` in Connect mode -------------------------------


@pytest.fixture
def cli_cfg(monkeypatch, connect, token_file):
    from hermes_cli import onepassword_secrets_cli as op_cli

    holder = {"cfg": {"secrets": {"onepassword": _cfg(connect, token_file)}}}
    monkeypatch.setattr(op_cli, "load_config", lambda: holder["cfg"])
    monkeypatch.setattr(op_cli, "save_config", lambda cfg: holder.__setitem__("cfg", cfg))
    monkeypatch.setattr(op_cli, "Console", lambda *a, **k: __import__("rich.console").console.Console(
        width=200, force_terminal=False, no_color=True))
    return op_cli, holder


def test_cli_status_reports_connect_mode_without_secrets(cli_cfg, token_file, capsys):
    import argparse
    op_cli, _ = cli_cfg
    assert op_cli.cmd_status(argparse.Namespace()) == 0
    out = capsys.readouterr().out
    assert "1Password Connect" in out and "owner-only" in out and "MCP_FASTMAIL_API_KEY" in out
    assert TOKEN not in out and FASTMAIL_VALUE not in out
    token_file.chmod(0o640)
    op_cli.cmd_status(argparse.Namespace())
    assert "mode 640" in capsys.readouterr().out


def test_cli_sync_dry_run_and_apply_use_connect(cli_cfg, monkeypatch, capsys):
    import argparse
    op_cli, _ = cli_cfg
    monkeypatch.delenv("MCP_FASTMAIL_API_KEY", raising=False)
    assert op_cli.cmd_sync(argparse.Namespace(apply=False)) == 0
    out = capsys.readouterr().out
    assert "would export" in out and FASTMAIL_VALUE not in out
    assert "MCP_FASTMAIL_API_KEY" not in os.environ
    assert op_cli.cmd_sync(argparse.Namespace(apply=True)) == 0
    assert os.environ["MCP_FASTMAIL_API_KEY"] == FASTMAIL_VALUE
    assert FASTMAIL_VALUE not in capsys.readouterr().out


def test_cli_sync_reports_a_refused_token_file(cli_cfg, token_file, capsys):
    import argparse
    op_cli, _ = cli_cfg
    token_file.chmod(0o604)
    assert op_cli.cmd_sync(argparse.Namespace(apply=False)) == 1
    assert "owner-only" in capsys.readouterr().out


def test_cli_set_and_setup_connect(cli_cfg, token_file):
    import argparse
    op_cli, holder = cli_cfg
    holder["cfg"] = {}
    args = argparse.Namespace(account=None, token_env=None, token=None, binary_path=None,
                              connect_token_file=str(token_file), connect_host="http://127.0.0.1:8083")
    assert op_cli.cmd_setup(args) == 0
    op_cfg = holder["cfg"]["secrets"]["onepassword"]
    assert op_cfg["enabled"] is True and op_cfg["connect_token_file"] == str(token_file)
    assert op_cli.cmd_set(argparse.Namespace(env_var="MCP_FASTMAIL_API_KEY", reference=REF)) == 0
    assert holder["cfg"]["secrets"]["onepassword"]["env"] == {"MCP_FASTMAIL_API_KEY": REF}
    token_file.chmod(0o640)
    holder["cfg"] = {}
    assert op_cli.cmd_setup(args) == 1
    assert holder["cfg"].get("secrets", {}).get("onepassword", {}).get("enabled") is not True
