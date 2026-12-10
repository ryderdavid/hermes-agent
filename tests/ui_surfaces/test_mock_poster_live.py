"""A real poster from pm's chrome-headless-shell over the bundled Studio page (hermes-agent-dc5.33). Skipped unless
pm has the package installed for this checkout (`hermes pm install chrome-headless-shell`) and the bundle is
present; the ordinary suite's sandboxed stores never have it."""
import time
from pathlib import Path

import pytest

from ui_surfaces import mock, mock_posters

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "mock_studio" / "crafted"


def test_pms_headless_shell_renders_a_real_poster(monkeypatch):
    shell = mock_posters.pm_headless_shell()
    if shell is None or not (mock_posters.BUNDLE_DIR / mock_posters.POSTER_PAGE).is_file():
        pytest.skip("pm's chrome-headless-shell or the Studio bundle is not installed")
    monkeypatch.delenv(mock_posters.EXECUTABLE_ENV, raising=False)
    renderer = mock_posters.default_renderer()
    assert renderer is not None and renderer.executable == shell
    fragment = mock.parse_fragment((FIXTURES / "astro_sequencer_hud.html").read_text(encoding="utf-8"),
                                   (FIXTURES / "astro_sequencer_hud.css").read_text(encoding="utf-8"))
    job = mock_posters.jobs_for({**fragment.payload_part(), "targets": ["macos-26"]}, mock_posters.BUNDLE_DIR)[0]
    started = time.monotonic()
    png = renderer(job)
    elapsed = time.monotonic() - started
    print(f"poster rendered by {shell} in {elapsed:.2f} s, {len(png)} bytes")
    assert png.startswith(mock_posters.PNG_MAGIC) and png.endswith(mock_posters.PNG_END)
    assert elapsed < mock_posters.RENDER_TIMEOUT_SECONDS
