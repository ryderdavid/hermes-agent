"""UI surfaces: titled, versioned interfaces an agent creates in a chat (docs/ui-surfaces.md).

Self-contained: the envelope and limits, the store in the session state database, the A2UI validator,
viewer capability negotiation, action checks and the diagnostics lines. The gateway glue is
``tui_gateway/methods_surfaces.py``; the model's entry point is ``tools/ui_render_tool.py``.
"""
