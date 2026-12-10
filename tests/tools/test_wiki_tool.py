"""``wiki_search`` / ``wiki_read`` model tools (OpenSpec ``assist-service``): offered only with a wiki
configured, read-only, confined to it. The wiki is a temp folder."""

from __future__ import annotations

import json

import pytest

from tools import wiki_tool as T
from tools.registry import registry


@pytest.fixture
def wiki(tmp_path, monkeypatch):
    home = tmp_path / "hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    root = tmp_path / "wiki"
    root.mkdir()
    (root / "Router.md").write_text("# Router\n\nHold the button for ten seconds.\n")
    (tmp_path / "Outside.md").write_text("router secrets")
    return home, root


def _configure(home, root):
    (home / "config.yaml").write_text(f"assist:\n  capture:\n    wiki_path: {root}\n")


def test_tools_are_offered_only_when_a_wiki_is_configured(wiki):
    home, root = wiki
    assert T._check_available() is False
    assert json.loads(T._search({"query": "router"}))["success"] is False
    _configure(home, root)
    assert T._check_available() is True
    (home / "config.yaml").write_text(f"assist:\n  capture:\n    wiki_path: {root / 'missing'}\n")
    assert T._check_available() is False


def test_search_then_read(wiki):
    home, root = wiki
    _configure(home, root)
    found = json.loads(T._search({"query": "router button", "limit": 3}))
    assert found == {"success": True, "hits": [
        {"path": "Router.md", "title": "Router", "snippet": "# Router Hold the button for ten seconds."}]}
    note = json.loads(T._read({"path": "Router.md"}))
    assert note["success"] is True and note["content"].startswith("# Router") and note["truncated"] is False
    assert json.loads(T._search({"query": ""}))["success"] is False


@pytest.mark.parametrize("path", ["../Outside.md", "/etc/hosts", "Missing.md", ""])
def test_read_refuses_anything_outside_the_wiki(wiki, path):
    home, root = wiki
    _configure(home, root)
    out = json.loads(T._read({"path": path}))
    assert out["success"] is False and "secrets" not in json.dumps(out)


def test_both_tools_are_registered_in_the_wiki_toolset_and_the_core_list():
    import toolsets
    assert registry.get_toolset_for_tool("wiki_search") == registry.get_toolset_for_tool("wiki_read") == "wiki"
    assert {"wiki_search", "wiki_read"} <= set(toolsets._HERMES_CORE_TOOLS)
    assert toolsets.TOOLSETS["wiki"]["tools"] == ["wiki_search", "wiki_read"]
