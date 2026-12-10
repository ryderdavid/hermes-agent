"""Mind map notes and helpers (OpenSpec ``assist-service``). Every wiki here is a temp folder."""

from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

import pytest

from hermes_cli.assist import mindmap

ROUTE = {"provider": "sub", "id": "writer", "label": "Writer"}
MAP = "---\nhermes-mindmap: 1\n---\n\n# Trip\n\n- Flights\n  - Morning\n- Hotel\n"


def _reply(value):
    text = value if isinstance(value, str) else json.dumps(value)
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=text))])


@pytest.fixture
def root(tmp_path):
    vault = tmp_path / "vault"
    (vault / ".obsidian").mkdir(parents=True)
    wiki_root = vault / "Wiki"
    wiki_root.mkdir()
    return wiki_root.resolve()


def test_put_get_list_round_trip(root):
    made = mindmap.put_note(root, "Mind Maps", "Trip", MAP)
    digest = hashlib.sha256(MAP.encode()).hexdigest()
    assert made == {"name": "Trip", "hash": digest}
    assert mindmap.get_note(root, "Mind Maps", "Trip.md") == {"name": "Trip", "content": MAP, "hash": digest}
    (root / "Mind Maps" / "Plain.md").write_text("# Not a map\n\n- a\n")
    notes = mindmap.list_notes(root, "Mind Maps")
    assert [(n["name"], n["title"], n["hash"], n["nodes"]) for n in notes] == [("Trip", "Trip", digest, 4)]
    assert isinstance(notes[0]["modified_at"], float)


def test_a_stale_base_hash_writes_nothing_and_reports_the_current_note(root):
    first = mindmap.put_note(root, "Mind Maps", "Trip", MAP)
    newer = MAP + "- Car\n"
    second = mindmap.put_note(root, "Mind Maps", "Trip", newer, first["hash"])
    with pytest.raises(mindmap.NoteConflict) as stale:
        mindmap.put_note(root, "Mind Maps", "Trip", MAP + "- Train\n", first["hash"])
    assert (stale.value.content, stale.value.hash) == (newer, second["hash"])
    assert (root / "Mind Maps" / "Trip.md").read_text() == newer


def test_a_new_note_never_replaces_an_existing_one(root):
    mindmap.put_note(root, "Mind Maps", "Trip", MAP)
    with pytest.raises(mindmap.NoteConflict) as taken:
        mindmap.put_note(root, "Mind Maps", "Trip", MAP + "- Car\n")
    assert taken.value.content == MAP
    with pytest.raises(mindmap.NoteConflict) as gone:  # edited a note that no longer exists
        mindmap.put_note(root, "Mind Maps", "Gone", MAP, "0" * 64)
    assert (gone.value.content, gone.value.hash) == ("", "")
    assert not (root / "Mind Maps" / "Gone.md").exists()


def test_only_mind_maps_inside_the_folder_are_touched(root, tmp_path):
    (root / "Mind Maps").mkdir()
    plain = root / "Mind Maps" / "Plain.md"
    plain.write_text("# Not a map\n")
    with pytest.raises(mindmap.NoteError):
        mindmap.put_note(root, "Mind Maps", "Plain", MAP, hashlib.sha256(b"# Not a map\n").hexdigest())
    with pytest.raises(mindmap.NoteError):
        mindmap.put_note(root, "Mind Maps", "New", "# No marker\n")
    for bad in ("../Up", "a/b", ".hidden", "", "x" * 200):
        with pytest.raises(mindmap.NoteError):
            mindmap.put_note(root, "Mind Maps", bad, MAP)
    with pytest.raises(mindmap.NoteError):
        mindmap.get_note(root, "Mind Maps", "Plain")
    with pytest.raises(mindmap.NoteError):
        mindmap.delete_note(root, "Mind Maps", "Plain")
    with pytest.raises(mindmap.NoteError):
        mindmap.check_kind("journal")
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "Linked").symlink_to(outside, target_is_directory=True)
    with pytest.raises(mindmap.NoteError):
        mindmap.put_note(root, "Linked", "Trip", MAP)
    with pytest.raises(mindmap.NoteError):
        mindmap.list_notes(None, "Mind Maps")
    assert plain.read_text() == "# Not a map\n" and list(outside.iterdir()) == []


def test_delete_moves_the_note_to_the_vault_trash(root):
    mindmap.put_note(root, "Mind Maps", "Trip", MAP)
    target = mindmap.delete_note(root, "Mind Maps", "Trip")
    assert target == root.parent / ".trash" / "Trip.md" and target.read_text() == MAP
    assert not (root / "Mind Maps" / "Trip.md").exists()
    mindmap.put_note(root, "Mind Maps", "Trip", MAP)
    assert mindmap.delete_note(root, "Mind Maps", "Trip").name == "Trip 2.md"


def test_expand_never_repeats_a_sibling_or_child():
    reply = {"children": [{"text": "Hotel"}, {"text": "morning."}, {"text": "Visas", "note": "Check early."},
                          "Insurance", {"text": "visas"}] + [{"text": f"Idea {n}"} for n in range(9)]}
    out = mindmap.expand("Trip", ["Flights"], ["Hotel"], ["Morning"], route=ROUTE, call=lambda **kw: _reply(reply))
    texts = [child["text"] for child in out]
    assert texts[:2] == ["Visas", "Insurance"] and len(texts) == 6
    assert out[0] == {"text": "Visas", "note": "Check early."} and "note" not in out[1]
    assert mindmap.expand("Trip", [], [], [], route=ROUTE, call=lambda **kw: _reply("nope")) == []


def test_from_chat_is_bounded_to_40_nodes_and_4_levels():
    def deep(level):
        return {"text": f"L{level}", "children": [deep(level + 1)] if level < 8 else []}
    reply = {"title": "Trip planning", "nodes": [deep(1)] + [{"text": f"Topic {n}"} for n in range(80)]}
    out = mindmap.from_chat([{"role": "user", "text": "plan a trip", "row_id": 1}], route=ROUTE,
                            call=lambda **kw: _reply(reply))
    assert out["title"] == "Trip planning" and mindmap.is_mindmap(out["markdown"])
    assert mindmap.node_count(out["markdown"]) == mindmap.MAX_NODES
    bullets = [line for line in out["markdown"].splitlines() if line.lstrip().startswith("- ")]
    assert max((len(line) - len(line.lstrip())) // 2 for line in bullets) == 2  # root + three levels
    assert "# Trip planning" in out["markdown"]


def test_from_chat_falls_back_to_the_prompts():
    turns = [{"role": "user", "text": "plan a trip\nwith details", "row_id": 1},
             {"role": "assistant", "text": "ok", "row_id": 2}, {"role": "user", "text": "book the hotel", "row_id": 3}]
    out = mindmap.from_chat(turns, title="Trip", route=ROUTE, call=lambda **kw: _reply("{}"))
    assert out == {"title": "Trip", "markdown": "---\nhermes-mindmap: 1\n---\n\n# Trip\n\n- plan a trip\n- book the hotel\n"}
