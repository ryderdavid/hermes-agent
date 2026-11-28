"""A canvas through the surface store (docs/ui-surfaces.md, part "Canvas"): create, edit against a base
revision, the stale refusal with what changed, idempotent request ids, the fallback text, and that a
load / edit / save keeps what the gateway does not understand."""

import pytest

from ui_surfaces import canvas, canvas_service
from ui_surfaces.canvas import CanvasRefused
from ui_surfaces.canvas_service import EditRefused
from ui_surfaces.store import SurfaceStore

STROKE = {"id": "s1", "kind": "stroke", "label": "", "points": [[0, 0], [4.5, 9]], "future": {"a": [None, 1.0]}}


def node(element_id, **over):
    return {"id": element_id, "kind": "node", "label": element_id.upper(), "x": 0, "y": 0, "w": 10, "h": 10, **over}


def create(db, ops=None, **over):
    args = {"name": "plan", "title": "Release plan", "fallback_text": "The release plan.", **over}
    return canvas_service.apply(db, "chat", ops if ops is not None else [
        {"op": "create", "element": node("a")}, {"op": "create", "element": node("b")},
        {"op": "connect", "id": "e1", "source": "a", "target": "b"}], **args)


def test_a_new_name_creates_the_canvas_at_revision_1_with_only_the_document_stored(db):
    edit = create(db)

    surface = SurfaceStore(db).find_by_name("chat", "plan")
    assert edit.created and edit.surface == surface and surface.revision == 1
    assert (surface.renderer, surface.renderer_version, surface.catalog_id, surface.actions) == ("canvas", "1", None, ("ask_about", "start_thread"))
    assert list(surface.payload) == ["document"]  # facts are never stored
    assert [e["id"] for e in surface.payload["document"]["elements"]] == ["a", "b", "e1"]
    assert surface.fallback_text == "The release plan." and "catalog_id" not in surface.envelope()


@pytest.mark.parametrize("over, code", [({"title": ""}, "invalid_title"), ({"fallback_text": " "}, "missing_fallback"),
                                        ({"name": "Bad Name"}, "invalid_name"),
                                        ({"fallback_text": "x" * 4001}, "fallback_too_long")])
def test_creating_needs_a_name_a_title_and_a_fallback(db, over, code):
    with pytest.raises(EditRefused) as info:
        create(db, **over)
    assert info.value.code == code and SurfaceStore(db).list_for("chat") == []


def test_an_edit_on_the_current_revision_is_stored_as_the_next_one(db):
    create(db)

    edit = canvas_service.apply(db, "chat", [{"op": "update", "id": "a", "patch": {"label": "Start"}}],
                                name="plan", base_revision=1)

    assert (edit.base_revision, edit.revision, edit.created) == (1, 2, False)
    assert edit.ops == [{"op": "update", "id": "a", "patch": {"label": "Start"}}]
    assert SurfaceStore(db).revisions("chat", edit.surface.surface_id) == [1, 2]
    # The same canvas by id, the way the app names it.
    by_id = canvas_service.apply(db, "chat", [{"op": "delete", "id": "b"}], surface_id=edit.surface.surface_id,
                                 base_revision=2)
    assert by_id.revision == 3 and [e["id"] for e in by_id.surface.payload["document"]["elements"]] == ["a"]


def test_a_stale_base_is_refused_with_the_current_revision_and_what_changed(db):
    create(db)
    canvas_service.apply(db, "chat", [{"op": "update", "id": "a", "patch": {"x": 99}},
                                      {"op": "create", "element": node("c")}], name="plan", base_revision=1)
    canvas_service.apply(db, "chat", [{"op": "delete", "id": "b"}], name="plan", base_revision=2)

    with pytest.raises(CanvasRefused) as info:
        canvas_service.apply(db, "chat", [{"op": "update", "id": "a", "patch": {"label": "mine"}}],
                             name="plan", base_revision=1)

    assert info.value.data == {"reason": "stale_revision", "revision": 3, "changed": ["a", "c", "b", "e1"]}
    assert info.value.code == 4090
    stored = SurfaceStore(db).find_by_name("chat", "plan")
    assert stored.revision == 3 and stored.payload["document"]["elements"][0]["label"] == "A"  # the newer work stands
    # From revision 2 only the delete (and its edge) is news.
    with pytest.raises(CanvasRefused) as info:
        canvas_service.apply(db, "chat", [{"op": "delete", "id": "a"}], name="plan", base_revision=2)
    assert info.value.data["changed"] == ["b", "e1"]
    # A base ahead of the store, a missing one and a base no longer kept are stale too.
    for base in (7, None):
        with pytest.raises(CanvasRefused) as info:
            canvas_service.apply(db, "chat", [{"op": "delete", "id": "a"}], name="plan", base_revision=base)
        assert info.value.data["revision"] == 3 and info.value.data["changed"] == ["a", "c"]


def test_changed_is_capped_at_fifty_ids(db):
    create(db)
    canvas_service.apply(db, "chat", [{"op": "create", "element": node(f"n{i}")} for i in range(80)],
                         name="plan", base_revision=1)

    with pytest.raises(CanvasRefused) as info:
        canvas_service.apply(db, "chat", [{"op": "delete", "id": "a"}], name="plan", base_revision=1)
    assert len(info.value.data["changed"]) == 50


def test_a_refused_batch_stores_nothing(db):
    create(db)

    with pytest.raises(CanvasRefused) as info:
        canvas_service.apply(db, "chat", [{"op": "create", "element": node("c")}, {"op": "delete", "id": "zz"}],
                             name="plan", base_revision=1)

    assert info.value.data == {"reason": "unknown_element", "id": "zz", "index": 1}
    stored = SurfaceStore(db).find_by_name("chat", "plan")
    assert stored.revision == 1 and len(stored.payload["document"]["elements"]) == 3
    with pytest.raises(CanvasRefused):  # a first batch that is refused creates no canvas
        create(db, [{"op": "delete", "id": "zz"}], name="other_plan")
    assert SurfaceStore(db).find_by_name("chat", "other_plan") is None


def test_hints_alone_change_no_revision_and_need_no_base(db):
    create(db)

    edit = canvas_service.apply(db, "chat", [{"op": "select", "ids": ["a"]}], name="plan", base_revision=None)
    stale_base = canvas_service.apply(db, "chat", [{"op": "set_viewport", "x": 1, "y": 2, "zoom": 2}],
                                      name="plan", base_revision=0)
    read = canvas_service.apply(db, "chat", [], name="plan")

    assert edit.ops == [] and edit.hints == {"select": ["a"]} and edit.revision == 1
    assert stale_base.hints == {"viewport": {"x": 1, "y": 2, "zoom": 2}} and read.hints == {} and read.ops == []
    assert SurfaceStore(db).revisions("chat", edit.surface.surface_id) == [1]


def test_a_request_id_is_applied_once(db):
    surface_id = create(db).surface.surface_id
    op = [{"op": "create", "element": node("c")}]

    first = canvas_service.apply(db, "chat", op, surface_id=surface_id, base_revision=1, request_id="r-1")
    canvas_service.apply(db, "chat", [{"op": "delete", "id": "b"}], surface_id=surface_id, base_revision=2,
                         request_id="r-2")
    again = canvas_service.apply(db, "chat", op, surface_id=surface_id, base_revision=1, request_id="r-1")

    assert (first.revision, first.repeat) == (2, False)
    assert (again.revision, again.repeat, again.ops) == (2, True, [])  # the first answer, not a stale refusal
    assert SurfaceStore(db).get("chat", surface_id).revision == 3
    with pytest.raises(CanvasRefused):  # a refusal is not remembered: the id can be retried
        canvas_service.apply(db, "chat", [{"op": "delete", "id": "zz"}], surface_id=surface_id, base_revision=3,
                             request_id="r-3")
    assert canvas_service.apply(db, "chat", [{"op": "delete", "id": "c"}], surface_id=surface_id, base_revision=3,
                                request_id="r-3").revision == 4


def test_the_fallback_is_regenerated_on_an_edit_unless_a_new_one_is_given(db):
    create(db)

    edited = canvas_service.apply(db, "chat", [{"op": "create", "element": node("c", label="Ship it")}],
                                  name="plan", base_revision=1).surface
    assert edited.fallback_text == 'Canvas "Release plan": 3 nodes, 1 edge. Labels: A; B; Ship it.'
    assert edited.title == "Release plan"

    given = canvas_service.apply(db, "chat", [{"op": "delete", "id": "c"}], name="plan", base_revision=2,
                                 fallback_text="Two steps left.", title="Release plan v2").surface
    assert (given.fallback_text, given.title) == ("Two steps left.", "Release plan v2")
    hinted = canvas_service.apply(db, "chat", [{"op": "select", "ids": []}], name="plan").surface
    assert hinted.fallback_text == "Two steps left."  # nothing changed, nothing rewritten


def test_the_app_cannot_reach_another_conversations_canvas_or_a_surface_that_is_not_one(db):
    surface_id = create(db).surface.surface_id
    store = SurfaceStore(db)
    card = store.save("chat", "s_aaaaaaaaaaaa", name="card", renderer="a2ui", renderer_version="1.0", catalog_id="c",
                      title="t", fallback_text="f", actions=(), payload={"messages": []})

    for key, target in (("other", surface_id), ("chat", card.surface_id), ("chat", "s_000000000000")):
        with pytest.raises(CanvasRefused) as info:
            canvas_service.apply(db, key, [{"op": "select", "ids": []}], surface_id=target, base_revision=1)
        assert info.value.data == {"reason": "unknown_surface"} and info.value.code == 4004
    with pytest.raises(EditRefused) as refused:  # the agent names a card it drew with ui_render
        canvas_service.apply(db, "chat", [], name="card")
    assert refused.value.code == "not_a_canvas" and store.get("chat", card.surface_id).renderer == "a2ui"
    store.remove("chat", surface_id)
    with pytest.raises(CanvasRefused):
        canvas_service.apply(db, "chat", [{"op": "delete", "id": "a"}], surface_id=surface_id, base_revision=2)


def test_a_placed_image_must_be_one_the_canvas_stores(db):
    image = {"id": "pic", "kind": "image", "label": "", "x": 0, "y": 0, "w": 10, "h": 10, "image_id": "img_" + "a" * 16}
    have = {("img_" + "a" * 16)}

    def exists(_surface_id, image_id):
        return image_id in have

    surface_id = create(db, [{"op": "create", "element": image}], image_exists=exists).surface.surface_id
    with pytest.raises(CanvasRefused) as info:
        canvas_service.apply(db, "chat", [{"op": "select", "ids": []},
                                          {"op": "update", "id": "pic", "patch": {"image_id": "img_" + "b" * 16}}],
                             surface_id=surface_id, base_revision=1, image_exists=exists)
    assert info.value.data["reason"] == "invalid_op" and info.value.data["index"] == 1
    for never_issued in ("img_shot_1", "../../etc/passwd"):  # no shape rule is needed: it is simply not stored
        with pytest.raises(CanvasRefused) as info:
            canvas_service.apply(db, "chat", [{"op": "create", "element": {**image, "id": "other",
                                                                          "image_id": never_issued}}],
                                 surface_id=surface_id, base_revision=1, image_exists=exists)
        assert info.value.data["reason"] == "invalid_op"
    have.clear()  # an image already in the document is not asked about again
    assert canvas_service.apply(db, "chat", [{"op": "update", "id": "pic", "patch": {"x": 5}}], surface_id=surface_id,
                                base_revision=1, image_exists=exists).revision == 2


def test_unknown_kinds_fields_and_engine_data_survive_load_edit_save(db):
    surface_id = create(db, [{"op": "create", "element": STROKE},
                             {"op": "create", "element": node("a", data={"k": [1, {"z": None}]}, zz=[1.5, "x"])}]
                        ).surface.surface_id
    store = SurfaceStore(db)
    # A page keeps private layout hints in engine_data, written with the one operation that sets it.
    foreign = {"engine": "some-engine", "version": "3", "data": {"hints": {"s1": [1, 2]}}}
    saved = canvas_service.apply(db, "chat", [{"op": "set_engine_data", "engine_data": foreign}],
                                 surface_id=surface_id, base_revision=1, request_id="req-engine")
    assert (saved.revision, saved.ops) == (2, [{"op": "set_engine_data", "engine_data": foreign}])
    assert canvas.dumps(store.revision_payload("chat", surface_id, 2)["document"]["engine_data"]) == canvas.dumps(foreign)
    repeat = canvas_service.apply(db, "chat", [{"op": "set_engine_data", "engine_data": None}],
                                  surface_id=surface_id, base_revision=1, request_id="req-engine")
    assert (repeat.repeat, repeat.revision) == (True, 2)  # idempotent by request id like any other batch
    with pytest.raises(CanvasRefused) as stale:
        canvas_service.apply(db, "chat", [{"op": "set_engine_data", "engine_data": None}], surface_id=surface_id,
                             base_revision=1)
    assert stale.value.data == {"reason": "stale_revision", "revision": 2, "changed": []}

    for revision in (2, 3, 4):
        canvas_service.apply(db, "chat", [{"op": "update", "id": "a", "patch": {"x": revision}}],
                             surface_id=surface_id, base_revision=revision)
    document = SurfaceStore(db).get("chat", surface_id).payload["document"]

    assert canvas.dumps(document["elements"][0]) == canvas.dumps(STROKE)
    assert canvas.dumps(document["engine_data"]) == canvas.dumps(foreign)
    assert document["elements"][1]["data"] == {"k": [1, {"z": None}]} and document["elements"][1]["zz"] == [1.5, "x"]
    assert canvas.check_document(document) is document


def test_the_transcript_row_follows_the_canvas(db):
    import json
    db.append_message("chat", "assistant", "", tool_calls=[
        {"id": "call_1", "type": "function", "function": {"name": "canvas_edit", "arguments": "{}"}}])
    surface = create(db, tool_call_id="call_1").surface
    db.append_message("chat", "tool", "{}", tool_name="canvas_edit", tool_call_id="call_1")
    from ui_surfaces import service
    service.annotate_pending(db, "chat")

    canvas_service.apply(db, "chat", [{"op": "create", "element": node("c", label="Third")}],
                         surface_id=surface.surface_id, base_revision=1)

    row = next(m for m in db.get_messages("chat") if m.get("tool_call_id") == "call_1" and m["role"] == "tool")
    meta = row["display_metadata"] if isinstance(row["display_metadata"], dict) else json.loads(row["display_metadata"])
    assert row["display_kind"] == "ui_surface"
    assert (meta["renderer"], meta["revision"], meta["surface_id"]) == ("canvas", 2, surface.surface_id)
    assert meta["fallback_text"] == 'Canvas "Release plan": 3 nodes, 1 edge. Labels: A; B; Third.'


def test_ui_render_does_not_take_over_a_canvas_name(db):
    from ui_surfaces import service
    from ui_surfaces.capabilities import ViewerSupport
    create(db)

    with pytest.raises(service.RenderRefused) as info:
        service.render(db, "chat", {"name": "plan", "title": "T", "fallback_text": "F", "a2ui": 'root = Text("x")'},
                       ViewerSupport(True, ("https://a2ui.org/specification/v1_0/catalogs/basic/catalog.json",)))
    assert info.value.code == "name_in_use" and SurfaceStore(db).find_by_name("chat", "plan").renderer == "canvas"
