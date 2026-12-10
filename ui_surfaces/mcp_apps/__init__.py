"""Rung 2: MCP App views mediated in the gateway (openspec mcp-apps-host, design M4, M6 and M8;
docs/ui-surfaces.md §14).

``meta`` reads what a server declares (a tool's ``_meta.ui``, the view resource), ``record`` is the stored,
replayable ``mcp_app`` surface, ``mediator`` holds every policy rule for messages a view sends and ``audit``
writes one payload-free line per message. Hosts (``Hermes.app``, later the dashboard and an opted-in phone)
only carry messages; the gateway glue is ``tui_gateway/methods_mcp_apps.py``.
"""
