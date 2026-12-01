"""Lazy ``default_headers`` factories for explicit base_url client construction."""

from __future__ import annotations


def _lazy_headers(module: str, name: str, pass_key: bool = False, pass_base: bool = False):
    """Header factory ``(api_key, base_url) -> dict`` importing ``module.name`` at call time.
    ``pass_key`` forwards ``(key, base_url=base)``; ``pass_base`` forwards ``(base)``."""
    def factory(key, base):
        import importlib
        fn = getattr(importlib.import_module(module), name)
        if pass_key:
            return fn(key, base_url=base)
        return fn(base) if pass_base else fn()
    return factory
