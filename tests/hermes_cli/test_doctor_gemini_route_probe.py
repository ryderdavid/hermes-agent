"""``hermes doctor`` checks route B (the metered Gemini API) from local state, never with an env key.

Route B reads its key from 1Password (GR14); an env ``GEMINI_API_KEY`` / ``GOOGLE_API_KEY`` changes
nothing (GR13). Doctor must therefore report enabled / reference / last key verdict and must not
call Google or 1Password Connect at all.
"""

from __future__ import annotations

import pytest

from agent import gemini_route as gr
from hermes_cli import doctor_connectivity as dc


@pytest.fixture
def no_network(monkeypatch):
    """Any HTTP or Connect call fails the test."""
    import httpx

    def _boom(*a, **kw):
        raise AssertionError("doctor must not make a network call for route B")

    monkeypatch.setattr(httpx, "get", _boom)
    monkeypatch.setattr(httpx, "post", _boom)
    monkeypatch.setattr(gr, "_connect_client", _boom)
    monkeypatch.setattr(gr, "get_key", _boom)


def _route(monkeypatch, *, enabled=True, key_ref=gr.DEFAULT_KEY_REF, state="works"):
    base = gr.settings({})
    monkeypatch.setattr(gr, "settings", lambda cfg=None: {**base, "enabled": enabled, "key_ref": key_ref})
    monkeypatch.setattr(gr, "key_state", lambda: state)


def test_gemini_profile_is_not_in_the_generic_env_key_loop():
    names = {entry[0].lower() for entry in dc._build_apikey_providers_list()}
    env_rows = [e for e in dc._build_apikey_providers_list() if "GEMINI_API_KEY" in e[1]]
    assert "gemini" not in names
    assert env_rows == []


def test_build_probes_has_the_route_b_row():
    dc._APIKEY_PROVIDERS_CACHE = None
    assert "Gemini API (route B)" in [label for label, _ in dc.build_probes()]


def test_env_key_with_route_off_is_reported_unused(monkeypatch, no_network):
    monkeypatch.setenv("GEMINI_API_KEY", "AIza-env-key-not-used")
    _route(monkeypatch, enabled=False)
    r = dc._probe_gemini_route()
    assert r.issues == []
    assert "GEMINI_API_KEY" in r.lines[0][2] and "not used" in r.lines[0][2]
    assert "AIza-env-key-not-used" not in repr(r)


def test_route_off_without_env_key_is_skipped(monkeypatch, no_network):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    _route(monkeypatch, enabled=False)
    assert dc._probe_gemini_route().lines == []


def test_enabled_without_reference_fails(monkeypatch, no_network):
    _route(monkeypatch, key_ref="")
    r = dc._probe_gemini_route()
    assert r.issues == [gr.MSG_NO_REF]


@pytest.mark.parametrize(("state", "glyph", "issue"), [
    ("works", "✓", None),
    ("refused", "✗", gr.MSG_REFUSED),
    ("unreachable", "⚠", gr.MSG_UNREACHABLE),
    ("unknown", "⚠", None),
])
def test_last_key_state_decides_the_row(monkeypatch, no_network, state, glyph, issue):
    monkeypatch.setenv("GEMINI_API_KEY", "AIza-env-key-not-used")  # ignored either way
    _route(monkeypatch, state=state)
    r = dc._probe_gemini_route()
    assert glyph in r.lines[0][0]
    if issue is None:
        assert r.issues == []
    else:
        assert len(r.issues) == 1 and r.issues[0].startswith(issue)
