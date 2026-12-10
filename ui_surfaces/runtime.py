"""The seam between the ``ui_render`` tool and the gateway that owns the session.

A tool handler runs on an agent thread and knows nothing of sockets; the gateway that serves the session
installs the function that resolves the live session, its viewers and its database, renders, and sends
the snapshot. Without one (a surface the tool was never meant for) the tool reports that plainly.
"""

from __future__ import annotations

from typing import Any, Callable, Optional, Protocol

from .service import Rendered

class Renderer(Protocol):
    def __call__(self, args: dict, tool_call_id: str | None, *, worker_target: tuple | None = None,
                 worker_media: str | None = None, worker_file: str | None = None) -> Rendered: ...


_renderer: Renderer | None = None


def bind_gateway(renderer: Renderer | None) -> None:
    """Install (or clear) the gateway's renderer."""
    global _renderer
    _renderer = renderer


def gateway_renderer() -> Renderer | None:
    return _renderer


class CanvasEditor(Protocol):
    def __call__(self, args: dict, tool_call_id: str | None, *, worker_target: tuple | None = None) -> tuple: ...


_canvas_editor: CanvasEditor | None = None


def bind_canvas(editor: CanvasEditor | None) -> None:
    """Install (or clear) the gateway half of ``canvas_edit``."""
    global _canvas_editor
    _canvas_editor = editor


def canvas_editor() -> CanvasEditor | None:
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


# The gateway halves of ``mock_render`` and ``mock_edit``: (args, tool_call_id) -> the tool result dict;
# raises mock_service.MockRefused.
_mock_tools: dict[str, Callable[[dict, Optional[str]], dict]] = {}


def bind_mock(render: Optional[Callable[[dict, Optional[str]], dict]],
              edit: Optional[Callable[[dict, Optional[str]], dict]]) -> None:
    """Install (or clear) the gateway halves of the mock tools."""
    _mock_tools.clear()
    if render is not None and edit is not None:
        _mock_tools.update(mock_render=render, mock_edit=edit)


def mock_tool(name: str) -> Optional[Callable[[dict, Optional[str]], dict]]:
    return _mock_tools.get(name)


# The gateway half of rung 1 for MCP results (``mcp_results.offer``): (candidates, tool_call_id) -> the stored
# and sent surface, or ``None`` when this turn draws nothing (no live session, no capable viewer, a local model).
_mcp_card_publisher: Optional[Callable[[list, Optional[str]], Any]] = None


def bind_mcp_cards(publisher: Optional[Callable[[list, Optional[str]], Any]]) -> None:
    """Install (or clear) the gateway half of rung 1 for MCP results."""
    global _mcp_card_publisher
    _mcp_card_publisher = publisher


def mcp_card_publisher() -> Optional[Callable[[list, Optional[str]], Any]]:
    return _mcp_card_publisher


# The gateway half of rung 2 for MCP results (``mcp_results.offer``): (app offer, tool_call_id) -> the stored and
# sent ``mcp_app`` surface, or ``None`` when no host may show it this turn.
_mcp_app_publisher: Optional[Callable[[Any, Optional[str]], Any]] = None


def bind_mcp_apps(publisher: Optional[Callable[[Any, Optional[str]], Any]]) -> None:
    """Install (or clear) the gateway half of rung 2 for MCP results."""
    global _mcp_app_publisher
    _mcp_app_publisher = publisher


def mcp_app_publisher() -> Optional[Callable[[Any, Optional[str]], Any]]:
    return _mcp_app_publisher
