"""The gateway removes the image files of canvases whose session was deleted (the rows go with the session,
inside the database): on the next ``ui.surface.list`` of any session of that profile."""

import base64

from tests.tui_gateway import test_ui_canvas as canvas_tests
from tui_gateway import server
from ui_surfaces import canvas_images

gw = canvas_tests.gw  # the fixture of the canvas tests


def test_a_deleted_sessions_canvas_images_are_removed_on_the_next_list(gw):
    from hermes_constants import get_hermes_home
    gw.edit(session_id="ui-2")
    surface = gw.store.find_by_name("other", "plan")
    put = gw.call("ui.canvas.image.put", session_id="ui-2", surface_id=surface.surface_id,
                  data_base64=base64.b64encode(canvas_tests.PNG).decode("ascii"))
    with server._session_home_scope(gw.sessions["ui-2"]):
        directory = canvas_images.image_directory(get_hermes_home(), "other", surface.surface_id)
    assert put["result"]["image_id"] and any(directory.iterdir())

    assert gw.db.delete_session("other") is True
    assert gw.store.get("other", surface.surface_id) is None and directory.exists()  # rows gone, files not yet

    assert gw.call("ui.surface.list")["result"]["surfaces"] == []

    assert not directory.exists() and gw.store.deleted() == []
    assert server._canvas_purge_deleted(gw.sessions["ui-1"], gw.store) == 0  # nothing left to do
