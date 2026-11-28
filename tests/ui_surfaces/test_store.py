"""The surface store: create, update, bounded history, scoped reads, removal, and its migration."""

import pytest

from ui_surfaces import limits
from ui_surfaces.store import SCHEMA_VERSION, SurfaceLimitError, SurfaceStore, conversation_id, downgrade, migrate

PAYLOAD = {"messages": [{"version": "1.0", "createSurface": {"surfaceId": "s_x", "components": []}}]}


def _save(store, conversation="chat", name="card", **over):
    fields = dict(name=name, renderer="a2ui", renderer_version="1.0", catalog_id="cat", title="Title",
                  fallback_text="Fallback", actions=("go",), payload=PAYLOAD, tool_call_id="call_1")
    fields.update(over)
    return store.save(conversation, store.reserve_id(conversation, fields["name"]), **fields)


def _tables(db) -> set:
    return {row[0] for row in db._read_all("SELECT name FROM sqlite_master WHERE name LIKE 'ui_surface%'")}


def test_create_then_get_and_list(db):
    store = SurfaceStore(db)
    assert store.list_for("chat") == [] and store.get("chat", "s_000000000000") is None  # nothing stored yet

    surface = _save(store)

    assert limits.SURFACE_ID_RE.fullmatch(surface.surface_id)
    assert (surface.revision, surface.status, surface.actions, surface.payload) == (1, "ready", ("go",), PAYLOAD)
    assert surface.message_id is None and surface.anchor_tool_call_id == "call_1"
    assert store.get("chat", surface.surface_id) == surface
    assert store.list_for("chat") == [surface]
    envelope = surface.envelope()
    assert envelope["schema"] == 1 and "message_id" not in envelope and "conversation_id" not in envelope
    assert "payload" not in surface.envelope(with_payload=False)


def test_the_same_name_updates_the_surface_and_bumps_the_revision(db):
    store = SurfaceStore(db)
    first = _save(store)

    second = _save(store, title="New title", fallback_text="New fallback", actions=(), tool_call_id="call_2")

    assert second.surface_id == first.surface_id and second.revision == 2
    assert (second.title, second.fallback_text, second.actions) == ("New title", "New fallback", ())
    assert second.created_at == first.created_at
    assert second.anchor_tool_call_id == "call_1"  # the transcript row a surface is anchored to never moves
    assert len(store.list_for("chat")) == 1
    assert store.revisions("chat", first.surface_id) == [1, 2]


def test_revision_history_keeps_the_last_fifty(db):
    store = SurfaceStore(db)
    for n in range(limits.MAX_REVISIONS_PER_SURFACE + 7):
        surface = _save(store, title=f"Title {n}")

    kept = store.revisions("chat", surface.surface_id)

    assert surface.revision == limits.MAX_REVISIONS_PER_SURFACE + 7
    assert kept == list(range(8, limits.MAX_REVISIONS_PER_SURFACE + 8))


def test_status_changes_are_revisions_and_removal_keeps_the_row(db):
    store = SurfaceStore(db)
    surface = _save(store)

    waiting = store.set_status("chat", surface.surface_id, "waiting")
    again = store.set_status("chat", surface.surface_id, "waiting")
    removed = store.remove("chat", surface.surface_id)

    assert (waiting.revision, waiting.status) == (2, "waiting")
    assert again.revision == 2  # no change, no revision
    assert (removed.revision, removed.status, removed.fallback_text) == (3, "removed", "Fallback")
    assert store.get("chat", surface.surface_id).status == "removed"
    assert store.revisions("chat", surface.surface_id) == [1, 2, 3]


def test_a_surface_of_another_conversation_looks_exactly_like_a_missing_one(db):
    store = SurfaceStore(db)
    mine, theirs = _save(store, "chat"), _save(store, "other")

    assert mine.surface_id != theirs.surface_id  # one name, two conversations, two surfaces
    assert store.get("chat", theirs.surface_id) is None
    assert store.get("chat", theirs.surface_id) == store.get("chat", "s_ffffffffffff")
    assert store.revisions("chat", theirs.surface_id) == []
    assert store.set_status("chat", theirs.surface_id, "removed") is None
    assert store.remove("chat", theirs.surface_id) is None
    store.set_anchor("chat", theirs.surface_id, 99)
    assert store.get("other", theirs.surface_id) == theirs  # untouched by every attempt above
    assert [s.surface_id for s in store.list_for("chat")] == [mine.surface_id]


def test_a_conversation_holds_at_most_two_hundred_surfaces(db):
    store = SurfaceStore(db)
    for n in range(limits.MAX_SURFACES_PER_CONVERSATION):
        _save(store, name=f"card_{n}")

    with pytest.raises(SurfaceLimitError):
        _save(store, name="one_too_many")

    assert len(store.list_for("chat")) == limits.MAX_SURFACES_PER_CONVERSATION
    assert _save(store, name="card_0").revision == 2  # updating an existing one still works
    assert _save(store, "other", name="one_too_many").revision == 1  # the limit is per conversation


def test_action_outcomes_are_remembered_first_one_wins(db):
    store = SurfaceStore(db)
    surface = _save(store)

    first = store.record_action("chat", "req-1", surface.surface_id, "go", {"kind": "follow_up", "revision": 1})
    second = store.record_action("chat", "req-1", surface.surface_id, "go", {"kind": "follow_up", "revision": 9})

    assert first == second == {"kind": "follow_up", "revision": 1}
    assert store.find_action("chat", "req-1") == {"surface_id": surface.surface_id, "action": "go", "result": first}
    assert store.find_action("other", "req-1") is None and store.find_action("chat", "req-2") is None


def test_surfaces_follow_the_conversation_across_a_compression_continuation(db):
    db.end_session("chat", "compression")
    db.create_session("chat-2", source="desktop", parent_session_id="chat")
    store = SurfaceStore(db)

    assert conversation_id(db, "chat") == conversation_id(db, "chat-2") == "chat"
    surface = _save(store, conversation_id(db, "chat"))
    assert store.get(conversation_id(db, "chat-2"), surface.surface_id) == surface
    assert conversation_id(db, "draft-with-no-row") == "draft-with-no-row"


def test_migration_up_and_down(db):
    store = SurfaceStore(db)
    assert _tables(db) == set()  # reads never create anything

    surface = _save(store)

    assert _tables(db) >= {"ui_surfaces", "ui_surface_revisions", "ui_surface_actions", "ui_surface_schema"}
    assert db._execute_write(migrate) == SCHEMA_VERSION  # idempotent
    assert store.get("chat", surface.surface_id) == surface

    assert downgrade(db) == 0

    assert _tables(db) == set()
    assert store.get("chat", surface.surface_id) is None and store.list_for("chat") == []
    assert db.get_session("chat") is not None  # nothing else in the state database is touched
    assert _save(store).revision == 1  # and the next write migrates up again


def test_a_row_annotated_before_a_downgrade_reads_as_an_ordinary_tool_row(db):
    from ui_surfaces import service
    db.append_message("chat", "assistant", "", tool_calls=[
        {"id": "call_1", "type": "function", "function": {"name": "ui_render", "arguments": "{}"}}])
    db.append_message("chat", "tool", '{"surface_id": "x"}', tool_name="ui_render", tool_call_id="call_1")
    surface = service.annotate_row(db, "chat", _save(SurfaceStore(db)))
    assert surface.message_id is not None

    downgrade(db)

    row = next(m for m in db.get_messages("chat") if m["id"] == surface.message_id)
    assert (row["role"], row["content"], row["tool_call_id"]) == ("tool", '{"surface_id": "x"}', "call_1")
    replay = [m for m in db.get_messages_as_conversation("chat") if m["role"] == "tool"]
    assert replay[0]["content"] == '{"surface_id": "x"}'


def test_a_surface_never_annotates_another_tools_row_that_reuses_its_call_id(db):
    """Annotation makes the API server expose a row's display metadata, so it must land on the surface
    tool's own result row only, even when a provider repeats a call id."""
    from ui_surfaces import service
    store = SurfaceStore(db)
    db.append_message("chat", "tool", '{"surface_id": "x"}', tool_name="ui_render", tool_call_id="call_dup")
    foreign = db.append_message("chat", "tool", "terminal output", tool_name="terminal", tool_call_id="call_dup")
    surface = store.save("chat", "s_0123456789ab", name="card", renderer="a2ui", renderer_version="1.0",
                         catalog_id="c", title="t", fallback_text="f", actions=(), payload={"messages": []},
                         tool_call_id="call_dup")

    annotated = service.annotate_row(db, "chat", surface)

    rows = {m["id"]: m for m in db.get_messages("chat")}
    assert rows[foreign].get("display_kind") is None and rows[foreign].get("display_metadata") is None
    assert rows[annotated.message_id]["tool_name"] == "ui_render"
    assert rows[annotated.message_id]["display_kind"] == "ui_surface"


def test_a_list_without_payloads_does_not_read_them(db):
    store = SurfaceStore(db)
    surface = _save(store)
    statements: list = []
    real = db._read_all
    db._read_all = lambda sql, params=(): statements.append(sql) or real(sql, params)
    try:
        (listed,) = store.list_for("chat", with_payload=False)
    finally:
        db._read_all = real
    assert listed.payload == {} and listed.envelope(with_payload=False) == surface.envelope(with_payload=False)
    assert "'{}' AS payload" in statements[-1] and " payload," not in statements[-1].replace("AS payload,", "")
    assert store.list_for("chat")[0].payload == PAYLOAD  # the default still carries it


def test_annotating_rows_that_are_already_right_opens_no_write_transaction(db):
    from ui_surfaces import service
    store = SurfaceStore(db)
    db.append_message("chat", "tool", '{"ok": true}', tool_name="ui_render", tool_call_id="call_1")
    store.save("chat", "s_0123456789ab", name="card", renderer="a2ui", renderer_version="1.0", catalog_id="c",
               title="t", fallback_text="f", actions=(), payload=PAYLOAD, tool_call_id="call_1")
    assert len(service.annotate_pending(db, "chat")) == 1  # the first pass writes the annotation and the anchor

    writes: list = []
    real = db._execute_write
    db._execute_write = lambda fn, **kw: writes.append(1) or real(fn, **kw)
    try:
        for _ in range(3):
            assert service.annotate_pending(db, "chat") == []
    finally:
        db._execute_write = real
    assert writes == []  # every later list and tool completion is a read
    row = next(m for m in db.get_messages("chat") if m["role"] == "tool")
    assert row["display_kind"] == "ui_surface" and row["display_metadata"]["surface_id"] == "s_0123456789ab"


def test_one_request_id_names_a_separate_record_for_each_kind_of_call(db):
    from ui_surfaces.store import ACTION_KIND, APPLY_KIND, CREATE_KIND
    store = SurfaceStore(db)
    surface = _save(store)
    store.record_action("chat", "same-id", surface.surface_id, "canvas.apply", {"revision": 7}, APPLY_KIND)
    assert store.find_action("chat", "same-id") is None  # an action with that id has not been taken
    action = store.record_action("chat", "same-id", surface.surface_id, "go", {"kind": "follow_up", "revision": 1})
    assert action == {"kind": "follow_up", "revision": 1}  # not the canvas batch's {"revision": 7}
    assert store.find_action("chat", "same-id", ACTION_KIND)["result"] == action
    assert store.find_action("chat", "same-id", APPLY_KIND)["result"] == {"revision": 7}
    assert store.find_action("chat", "same-id", CREATE_KIND) is None
