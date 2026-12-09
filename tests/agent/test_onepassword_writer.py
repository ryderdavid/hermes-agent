"""1Password Connect item writer (spec keys-settings task 2.1): only items Hermes created and tagged
``hermes`` may change. Connect is a fake server on 127.0.0.1 holding items in memory; nothing
reaches a real vault.
"""

from __future__ import annotations

import copy
import json
import logging
import os
import secrets
import string
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

import pytest

from agent.onepassword_connect import ConnectClient, ConnectError
from agent.onepassword_writer import ItemWriter, NotHermesItem, is_hermes_item

VAULT_ID = "alpjhqflamutqf2qksgdvhi54a"
TOKEN = "connect-token-under-test-w"
FOREIGN_VALUE = "fv8k2m4n6p1q3r5s7tUVWX"  # an item Hermes did not create

pytestmark = pytest.mark.skipif(os.name == "nt", reason="fake server tests are POSIX-only like their neighbours")


def _new_id() -> str:
    return "".join(secrets.choice(string.ascii_lowercase + string.digits) for _ in range(26))


class FakeVault:
    """One vault (``HomeAgentic``) of items kept in memory, served over Connect's REST shape.
    ``fail`` maps an HTTP method to a status every such request gets. ``calls`` records
    ``(method, path)``; bodies are never recorded. ``hide_new``: how many requests on a just-created
    item's own path answer 404 before it shows (Connect's sync lag); ``hidden`` counts them down."""

    def __init__(self):
        self.items: dict[str, dict] = {}
        self.fail: dict[str, int] = {}
        self.hide_new = 0
        self.hidden: dict[str, int] = {}
        self.calls: list[tuple[str, str]] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _send(self, status, body=None):
                data = b"" if body is None else json.dumps(body).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                if data:
                    self.wfile.write(data)

            def _body(self):
                length = int(self.headers.get("Content-Length") or 0)
                return json.loads(self.rfile.read(length) or b"null")

            def _route(self, method):
                url = urlparse(self.path)
                outer.calls.append((method, url.path))
                if method in outer.fail:
                    return self._send(outer.fail[method], {"message": "forced"})
                if self.headers.get("Authorization") != f"Bearer {TOKEN}":
                    return self._send(401, {"message": "unauthorized"})
                parts = [unquote(p) for p in url.path.strip("/").split("/")]
                query = parse_qs(url.query).get("filter", [""])[0]
                if parts == ["v1", "vaults"] and method == "GET":
                    ok = query == 'name eq "HomeAgentic"'
                    return self._send(200, [{"id": VAULT_ID, "name": "HomeAgentic"}] if ok else [])
                if parts == ["v1", "vaults", VAULT_ID] and method == "GET":
                    return self._send(200, {"id": VAULT_ID, "name": "HomeAgentic"})
                if parts[:4] != ["v1", "vaults", VAULT_ID, "items"]:
                    return self._send(404, {"message": "not found"})
                if len(parts) == 4 and method == "GET" and not query:
                    return self._send(200, [{"id": i, "title": it["title"], "tags": it.get("tags") or [],
                                             "createdAt": it.get("createdAt", "")}
                                            for i, it in outer.items.items() if not outer.hidden.get(i)])
                if len(parts) == 4 and method == "GET":
                    title = query.removeprefix('title eq "').removesuffix('"')
                    return self._send(200, [{"id": i, "title": it["title"]} for i, it in outer.items.items()
                                            if it["title"] == title])
                if len(parts) == 4 and method == "POST":
                    item = self._body()
                    item["id"] = _new_id()
                    outer.items[item["id"]] = item
                    if outer.hide_new:
                        outer.hidden[item["id"]] = outer.hide_new
                    return self._send(200, item)
                item_id = parts[4] if len(parts) == 5 else None
                if outer.hidden.get(item_id):
                    outer.hidden[item_id] -= 1
                    return self._send(404, {"message": "not found"})
                if item_id not in outer.items:
                    return self._send(404, {"message": "not found"})
                if method == "GET":
                    return self._send(200, outer.items[item_id])
                if method == "PUT":
                    item = self._body()
                    outer.items[item_id] = item
                    return self._send(200, item)
                if method == "DELETE":
                    del outer.items[item_id]
                    return self._send(204)
                return self._send(405, {"message": "method"})

            def do_GET(self):
                self._route("GET")

            def do_POST(self):
                self._route("POST")

            def do_PUT(self):
                self._route("PUT")

            def do_DELETE(self):
                self._route("DELETE")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def add_foreign(self, title="Fastmail MCP", value=FOREIGN_VALUE, tags=()) -> str:
        """An item someone else made (no ``hermes_slot`` field)."""
        item_id = _new_id()
        self.items[item_id] = {"id": item_id, "title": title, "tags": list(tags), "category": "API_CREDENTIAL",
                               "fields": [{"id": "credential", "label": "credential", "type": "CONCEALED",
                                           "value": value}]}
        return item_id

    def value(self, item_id, field="credential"):
        for entry in self.items[item_id]["fields"]:
            if entry.get("id") == field or entry.get("label") == field:
                return entry.get("value")
        return None

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def vault():
    server = FakeVault()
    yield server
    server.close()


@pytest.fixture
def writer(vault):
    return ItemWriter(ConnectClient(vault.url, TOKEN), "HomeAgentic")


NEW_VALUE = "nw3e5r7t9y1u2i4o6pASDF"
OTHER_VALUE = "ot1a3s5d7f9g2h4j6kGHJK"


def test_create_tags_the_item_and_reads_back(writer, vault):
    item_id = writer.create("LINEAR_API_KEY", NEW_VALUE)
    item = vault.items[item_id]
    assert item["tags"] == ["hermes", "LINEAR_API_KEY"]
    assert item["title"] == "hermes_LINEAR_API_KEY"
    assert {f["id"]: f["type"] for f in item["fields"]} == {"credential": "CONCEALED", "hermes_slot": "STRING"}
    assert is_hermes_item(item)
    assert writer.read(item_id) == NEW_VALUE
    assert writer.reference(item_id) == f"op://{VAULT_ID}/{item_id}/credential"


def test_write_to_an_untagged_item_is_refused(writer, vault):
    """Verify (2.1): update, restore and delete of an item Hermes did not create send no write."""
    foreign = vault.add_foreign()
    before = copy.deepcopy(vault.items[foreign])
    vault.calls.clear()
    for action in (lambda: writer.update(foreign, NEW_VALUE), lambda: writer.delete(foreign),
                   lambda: writer.restore_previous(foreign)):
        with pytest.raises(NotHermesItem) as caught:
            action()
        assert caught.value.kind == "not_hermes_item"
    assert vault.items[foreign] == before
    assert {m for m, _ in vault.calls} == {"GET"}


def test_tagged_but_not_created_by_hermes_is_refused(writer, vault):
    """A ``hermes`` tag added by hand is not enough: the item must carry the writer's slot field."""
    foreign = vault.add_foreign(tags=("hermes",))
    with pytest.raises(NotHermesItem):
        writer.update(foreign, NEW_VALUE)
    assert vault.value(foreign) == FOREIGN_VALUE


def test_update_keeps_the_previous_value_and_restore_swaps(writer, vault):
    item_id = writer.create("GH_PAT", NEW_VALUE)
    writer.update(item_id, OTHER_VALUE)
    assert (vault.value(item_id), vault.value(item_id, "previous_credential")) == (OTHER_VALUE, NEW_VALUE)
    assert writer.has_previous(item_id)
    writer.restore_previous(item_id)
    assert (vault.value(item_id), vault.value(item_id, "previous_credential")) == (NEW_VALUE, OTHER_VALUE)
    assert is_hermes_item(vault.items[item_id])


def test_delete_own_item(writer, vault):
    item_id = writer.create("GH_PAT", NEW_VALUE)
    writer.delete(item_id)
    assert item_id not in vault.items


def test_item_id_for_missing_item(writer, vault):
    assert writer.item_id_for(f"op://{VAULT_ID}/{_new_id()}/credential") is None
    foreign = vault.add_foreign(title="Fastmail MCP")
    assert writer.item_id_for("op://HomeAgentic/Fastmail MCP/credential") == foreign


def test_errors_never_carry_the_value(writer, vault, caplog):
    caplog.set_level(logging.DEBUG)
    vault.fail["POST"] = 500
    with pytest.raises(ConnectError) as caught:
        writer.create("GH_PAT", NEW_VALUE)
    assert NEW_VALUE not in str(caught.value) and "500" in str(caught.value)
    assert all(NEW_VALUE not in r.getMessage() for r in caplog.records)


def test_writes_ignore_proxy_settings(writer, vault, monkeypatch):
    """trust_env=False on every request: a proxy in the environment never sees the bearer token."""
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")  # discard port: a proxied request would fail
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    item_id = writer.create("GH_PAT", NEW_VALUE)
    writer.update(item_id, OTHER_VALUE)
    writer.delete(item_id)
    assert item_id not in vault.items



# ── Connect sync lag after a write (hermes-agent-m6e.7) ───────────────────────────────────────

@pytest.fixture
def slept(monkeypatch):
    import agent.onepassword_writer as writer_mod
    delays: list[float] = []
    monkeypatch.setattr(writer_mod, "_sleep", delays.append, raising=False)
    return delays


def test_read_after_write_waits_for_a_new_item(writer, vault, slept):
    vault.hide_new = 2
    item_id = writer.create("GH_PAT", NEW_VALUE)
    assert writer.read_after_write(item_id) == NEW_VALUE
    assert len(slept) == 2


def test_read_after_write_gives_up_within_five_seconds(writer, vault, slept):
    vault.hide_new = 100
    item_id = writer.create("GH_PAT", NEW_VALUE)
    with pytest.raises(ConnectError) as caught:
        writer.read_after_write(item_id)
    assert caught.value.kind == "not_found"
    assert 0 < sum(slept) <= 5.0


def test_delete_new_waits_for_the_item_and_confirms_it_is_gone(writer, vault, slept):
    vault.hide_new = 3
    item_id = writer.create("GH_PAT", NEW_VALUE)
    writer.delete_new(item_id)
    assert item_id not in vault.items
    assert [m for m, _ in vault.calls].count("DELETE") == 1


def test_delete_new_never_takes_an_unseen_item_as_deleted(writer, vault, slept):
    """A 404 before any DELETE is sync lag, not absence: the call fails and the item is not gone."""
    vault.hide_new = 100
    item_id = writer.create("GH_PAT", NEW_VALUE)
    with pytest.raises(ConnectError) as caught:
        writer.delete_new(item_id)
    assert caught.value.kind == "not_found"
    assert item_id in vault.items
    assert "DELETE" not in [m for m, _ in vault.calls]
    assert sum(slept) <= 5.0


def test_delete_new_reports_the_status_connect_answered(writer, vault, slept):
    item_id = writer.create("GH_PAT", NEW_VALUE)
    vault.fail["DELETE"] = 500
    with pytest.raises(ConnectError) as caught:
        writer.delete_new(item_id)
    assert (caught.value.kind, caught.value.status) == ("unreachable", 500)
    assert item_id in vault.items


def test_delete_new_refuses_an_item_hermes_did_not_create(writer, vault, slept):
    foreign = vault.add_foreign()
    with pytest.raises(NotHermesItem):
        writer.delete_new(foreign)
    assert foreign in vault.items


def test_find_hermes_item_for_a_slot(writer, vault):
    assert writer.find_hermes_item("GH_PAT") is None
    vault.add_foreign(title="Hand tagged", tags=("hermes", "GH_PAT"))  # no hermes_slot field
    other = writer.create("LINEAR_API_KEY", OTHER_VALUE)
    assert writer.find_hermes_item("GH_PAT") is None
    own = writer.create("GH_PAT", NEW_VALUE)
    assert writer.find_hermes_item("GH_PAT") == own
    assert writer.find_hermes_item("LINEAR_API_KEY") == other
    assert writer.find_hermes_item("GH_PAT", exclude_ref=writer.reference(own)) is None


def test_reuse_retitles_and_drops_the_previous_value(writer, vault):
    """An item from before the hermes_<slot> titles (``Ynab key``) is still found by its markers;
    reusing it renames it and keeps no previous value."""
    item_id = writer.create("YNAB_API_KEY", NEW_VALUE)
    writer.update(item_id, OTHER_VALUE)
    vault.items[item_id]["title"] = "Ynab key"
    assert writer.find_hermes_item("YNAB_API_KEY") == item_id
    writer.reuse(item_id, "YNAB_API_KEY", NEW_VALUE)
    assert vault.items[item_id]["title"] == "hermes_YNAB_API_KEY"
    assert vault.value(item_id) == NEW_VALUE
    assert vault.value(item_id, "previous_credential") is None
    assert is_hermes_item(vault.items[item_id])


def test_title_alone_does_not_make_an_item_hermes(writer, vault):
    foreign = vault.add_foreign(title="hermes_GH_PAT")
    assert writer.find_hermes_item("GH_PAT") is None
    with pytest.raises(NotHermesItem):
        writer.update(foreign, NEW_VALUE)


def test_find_hermes_item_picks_the_newest_of_several(writer, vault):
    """Two failed moves left two items for the slot (as live, 2026-12-08): the newest is reused."""
    older = writer.create("YNAB_API_KEY", NEW_VALUE)
    newer = writer.create("YNAB_API_KEY", NEW_VALUE)
    vault.items[older]["createdAt"] = "2026-12-09T00:49:25Z"
    vault.items[newer]["createdAt"] = "2026-12-09T00:58:17Z"
    assert writer.find_hermes_item("YNAB_API_KEY") == newer
    vault.items[older]["createdAt"] = "2026-12-09T01:00:00Z"
    assert writer.find_hermes_item("YNAB_API_KEY") == older
