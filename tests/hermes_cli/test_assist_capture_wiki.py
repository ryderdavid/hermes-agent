"""Wiki capture, save, search and read (OpenSpec ``assist-service``). Every wiki here is a temp folder:
no test touches a real vault."""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace

import hermes_yaml as yaml
import pytest

from hermes_cli.assist import capture, wiki

ROUTE = {"provider": "sub", "id": "writer", "label": "Writer"}
TURNS = [{"role": "user", "text": "how do I reset the router?", "row_id": 1},
         {"role": "assistant", "text": "Hold the button for ten seconds.", "row_id": 2}]
SECRET = "the key is sk-" + "a1B2c3D4e5F6g7H8i9J0" * 2


def _reply(text):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=text))])


@pytest.fixture
def root(tmp_path):
    vault = tmp_path / "vault"
    (vault / ".obsidian").mkdir(parents=True)
    wiki_root = vault / "Wiki"
    (wiki_root / "projects").mkdir(parents=True)
    (wiki_root / "projects" / "Router.md").write_text(
        "---\ntitle: Router setup\n---\n\nThe router resets when you hold the button for ten seconds.\n")
    (wiki_root / "Garden.md").write_text("# Garden plan\n\nTomatoes go by the south wall.\n")
    (wiki_root / ".obsidian").mkdir()
    (wiki_root / ".obsidian" / "router.md").write_text("router internals")
    return wiki_root.resolve()


def _item(**over):
    return {"title": "Reset the router", "kind": "howto", "body_md": "Hold the button for ten seconds.",
            "tags": ["Home Network", "router"], "confidence": 0.8, **over}


def test_capture_cleans_what_the_model_returns():
    reply = {"items": [_item(), _item(title="Reset the router"), _item(title="Odd kind", kind="rumour", confidence=7),
                       _item(title="", body_md="x"), _item(title="Key", body_md=SECRET)]
                      + [_item(title=f"Extra {n}") for n in range(6)],
             "round_summary": "Router reset."}
    import json
    out = capture.capture(TURNS, route=ROUTE, call=lambda **kw: _reply(json.dumps(reply)))
    titles = [item["title"] for item in out["items"]]
    assert len(titles) == capture.MAX_ITEMS and titles[:2] == ["Reset the router", "Odd kind"]
    assert "Key" not in titles and "" not in titles
    first, odd = out["items"][0], out["items"][1]
    assert set(first) == {"id", "title", "kind", "body_md", "tags", "confidence"}
    assert first["tags"] == ["home-network", "router"] and first["id"].startswith("cap_")
    assert odd["kind"] == "fact" and odd["confidence"] == 1.0
    assert out["round_summary"] == "Router reset."


@pytest.mark.parametrize("reply", ["", "no json", '{"items": "none"}'])
def test_capture_falls_back_to_nothing(reply):
    out = capture.capture(TURNS, route=ROUTE, call=lambda **kw: _reply(reply))
    assert out["items"] == [] and isinstance(out["round_summary"], str)


def test_capture_with_nothing_new_makes_no_call():
    calls = []
    assert capture.capture([], route=ROUTE, call=lambda **kw: calls.append(kw)) == {"items": [], "round_summary": ""}
    assert calls == []


def test_save_writes_new_inbox_notes_with_the_source_chat(root):
    out = capture.save(root, "_raw", [_item()], session_id="20261210_101010_abc123", session_title="Home network",
                       today=date(2026, 12, 10))
    assert out == {"saved": [{"path": "_raw/2026-12-10-reset-the-router.md", "title": "Reset the router"}],
                   "refused": []}
    text = (root / "_raw" / "2026-12-10-reset-the-router.md").read_text()
    front, body = wiki.split_frontmatter(text)
    meta = yaml.safe_load(front)
    assert meta["title"] == "Reset the router" and meta["capture_source"] == "hermes-assist"
    assert meta["source_session_id"] == "20261210_101010_abc123" and meta["source_session_title"] == "Home network"
    assert meta["lifecycle"] == "draft" and meta["tags"] == ["home-network", "router"]
    assert meta["sources"] == ["Home network (2026-12-10)"] and meta["capture_kind"] == "howto"
    assert "## Reset the router" in body and "Hold the button for ten seconds." in body


def test_save_never_overwrites(root):
    kwargs = {"session_id": "s", "today": date(2026, 12, 10)}
    first = capture.save(root, "_raw", [_item()], **kwargs)["saved"][0]["path"]
    original = (root / first).read_text()
    second = capture.save(root, "_raw", [_item(body_md="A different body.")], **kwargs)["saved"][0]["path"]
    assert (first, second) == ("_raw/2026-12-10-reset-the-router.md", "_raw/2026-12-10-reset-the-router-2.md")
    assert (root / first).read_text() == original
    assert "A different body." in (root / second).read_text()


def test_save_refuses_secrets_and_keeps_the_rest(root):
    out = capture.save(root, "_raw", [_item(title="Key", body_md=SECRET), _item()], session_id="s")
    assert [note["title"] for note in out["saved"]] == ["Reset the router"]
    assert out["refused"] == [{"title": "Key", "reason": "secret"}]
    assert all(SECRET not in path.read_text() for path in (root / "_raw").iterdir())


def test_save_stays_inside_the_wiki(root, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "escape").symlink_to(outside, target_is_directory=True)
    with pytest.raises(capture.CaptureError):
        capture.save(root, "escape", [_item()], session_id="s")
    with pytest.raises(capture.CaptureError):
        capture.save(None, "_raw", [_item()], session_id="s")
    assert list(outside.iterdir()) == []


def test_search_finds_notes_and_ranks_titles_first(root):
    hits = wiki.search(root, "router button")
    assert [hit["path"] for hit in hits] == ["projects/Router.md"]
    assert hits[0]["title"] == "Router setup" and "ten seconds" in hits[0]["snippet"]
    assert wiki.search(root, "garden")[0] == {"path": "Garden.md", "title": "Garden plan",
                                              "snippet": "# Garden plan Tomatoes go by the south wall."}
    assert wiki.search(root, "zeppelin") == [] and wiki.search(root, "") == []


def test_search_and_read_are_confined_to_the_wiki(root, tmp_path):
    outside = tmp_path / "private"
    outside.mkdir()
    (outside / "Secret.md").write_text("router passwords live here")
    (root / "linkdir").symlink_to(outside, target_is_directory=True)
    (root / "Linked.md").symlink_to(outside / "Secret.md")
    paths = [hit["path"] for hit in wiki.search(root, "router", limit=25)]
    assert paths == ["projects/Router.md"]  # no dot folder, no symlink out of the wiki
    for bad in ("../private/Secret.md", str(outside / "Secret.md"), "linkdir/Secret.md", "Linked.md",
                ".obsidian/router.md", "Missing.md", ""):
        with pytest.raises(wiki.WikiError):
            wiki.read(root, bad)
    note = wiki.read(root, "projects/Router")
    assert note["path"] == "projects/Router.md" and note["title"] == "Router setup" and not note["truncated"]
    with pytest.raises(wiki.WikiError):
        wiki.search(None, "router")
