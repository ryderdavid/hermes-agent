"""The seam between the ``ui_render`` tool and the gateway that owns the session.

A tool handler runs on an agent thread and knows nothing of sockets; the gateway that serves the session
installs the function that resolves the live session, its viewers and its database, renders, and sends
the snapshot. Without one (a surface the tool was never meant for) the tool reports that plainly.
"""

from __future__ import annotations

from typing import Callable, Optional

from .service import Rendered

# (args, tool_call_id) -> Rendered; raises service.RenderRefused.
_renderer: Optional[Callable[[dict, Optional[str]], Rendered]] = None


def bind_gateway(renderer: Optional[Callable[[dict, Optional[str]], Rendered]]) -> None:
    """Install (or clear) the gateway's renderer."""
    global _renderer
    _renderer = renderer


def gateway_renderer() -> Optional[Callable[[dict, Optional[str]], Rendered]]:
    return _renderer


# (args, tool_call_id) -> (canvas_service.Edit, envelope, viewer can draw); raises canvas.CanvasRefused
# or canvas_service.EditRefused.
_canvas_editor: Optional[Callable[[dict, Optional[str]], tuple]] = None


def bind_canvas(editor: Optional[Callable[[dict, Optional[str]], tuple]]) -> None:
    """Install (or clear) the gateway half of ``canvas_edit``."""
    global _canvas_editor
    _canvas_editor = editor


def canvas_editor() -> Optional[Callable[[dict, Optional[str]], tuple]]:
    return _canvas_editor


# (args, tool_call_id) -> the ``ui_ask`` outcome as a dict; raises service.RenderRefused. It returns only
# when the form is answered, timed out or abandoned.
_asker: Optional[Callable[[dict, Optional[str]], dict]] = None


def bind_asker(asker: Optional[Callable[[dict, Optional[str]], dict]]) -> None:
    """Install (or clear) the gateway half of ``ui_ask``."""
    global _asker
    _asker = asker


def gateway_asker() -> Optional[Callable[[dict, Optional[str]], dict]]:
    return _asker
