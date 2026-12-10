"""Assist service: the logic behind the ``assist.*`` RPC methods (``tui_gateway/methods_assist.py``),
the routed turn (``prompt.submit`` ``route``) and the wiki model tools (``tools/wiki_tool.py``).

OpenSpec change ``assist-service``; the wire contract the Android client is coded against is
``docs/assist-protocol.md`` in hermes-compose. Everything here is plain functions over data the caller
hands in (a config mapping, a message list, a wiki root), so each part is testable without a gateway.
Model calls go through :mod:`hermes_cli.assist.llm` only: the auxiliary path, a hard deadline, and a
documented fallback instead of an error.
"""
