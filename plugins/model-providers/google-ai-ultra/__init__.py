"""Google AI Ultra plan provider (``google-ai-ultra``), vendored from the official ``google`` plugin.

Source: https://github.com/NousResearch/hermes-official-plugins, directory ``google``, commit
``006253fa6fd766b05461b44b28aa613111be701b`` (plugin version 1.0.2). See ``NOTICE`` for what was
taken and what differs. Only the ``google-ai-ultra`` profile is registered: upstream's ``gemini``
profile (``api_key.py``, ``client.py``) is not vendored, so this fork's own ``gemini`` plugin
(route B, the metered Gemini API) and ``antigravity`` stay exactly as they are.

Registered from ``__init__.py`` (not a submodule) because ``providers.bundled_profiles()``
re-executes only the package ``__init__.py`` on later passes. The profile is off until
``google_ai_ultra.enabled`` is true (``fork.py``).
"""

from __future__ import annotations

from providers import register_provider

from .fork import build_profile

google_ai_ultra = build_profile()

register_provider(google_ai_ultra)
