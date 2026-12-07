"""Mock posters (openspec mock-studio MS8, tasks 2.7): rendered in the background by the poster worker over the
bundled Studio page, cached by fragment hash, pack, pack version, state and width class, served by reference;
when the worker is down the card falls back to the mock's text. The browser is faked: a renderer that records
its jobs, and for the Chromium runner a stand-in executable that writes a PNG where it was told."""

import base64
import json
import stat
import sys

import pytest

from tests.tui_gateway import test_ui_canvas as canvas_tests
from tests.tui_gateway import test_ui_mock as mock_tests
from tests.tui_gateway.test_ui_mock import case, render_args
from tests.waiting import wait_until
from tui_gateway import server
from ui_surfaces import mock_posters

gw = canvas_tests.gw
mk = mock_tests.mk  # the fixture of the mock tests
PNG = mock_posters.PNG_MAGIC + b"\x00" * 24


class FakeRenderer:
    def __init__(self):
        self.jobs: list = []

    def __call__(self, job):
        self.jobs.append(job)
        return PNG + job.poster_id.encode()


@pytest.fixture
def worker(monkeypatch):
    renderer = FakeRenderer()
    made = mock_posters.PosterWorker(renderer)
    monkeypatch.setitem(server._mock_state, "worker", made)
    yield made, renderer
    made.join()


def test_a_render_gets_its_posters_in_the_background_and_they_are_served_by_reference(mk, worker):
    _worker, renderer = worker
    mk.render(render_args(case("crafted_astro_sequencer_hud")))
    wait_until(lambda: mk.gw.events("ui.mock.posters"))
    surface = mk.stored("astro-sequencer-hud")
    assert [(job.pack, job.state, job.width_class) for job in renderer.jobs] == [
        ("macos-26", "populated", "compact"), ("macos-26", "empty", "compact"), ("macos-26", "error", "compact")]
    assert all(job.tree == surface.payload["tree"] and job.rules == surface.payload["rules"] for job in renderer.jobs)
    event = mk.gw.events("ui.mock.posters")[-1]
    assert event["surface_id"] == surface.surface_id and event["poster_status"] == "ready" and len(event["posters"]) == 3
    got = mk.gw.call("ui.surface.get", surface_id=surface.surface_id)["result"]["surface"]["payload"]
    assert got["poster_status"] == "ready" and got["posters"] == event["posters"]
    first = got["posters"][0]["poster_id"]
    png = mk.gw.call("ui.mock.poster.get", surface_id=surface.surface_id, poster_id=first)["result"]
    assert base64.b64decode(png["data_base64"]) == PNG + first.encode() and png["content_type"] == "image/png"
    assert "data_base64" not in json.dumps(mk.gw.events("ui.surface.snapshot"))  # never in the envelope


def test_a_cached_poster_is_never_rendered_again(mk, worker):
    made, renderer = worker
    mk.render(render_args(case("crafted_astro_sequencer_hud")))
    wait_until(lambda: mk.gw.events("ui.mock.posters"))
    surface = mk.stored("astro-sequencer-hud")
    cache = server._mock_poster_cache(mk.gw.sessions["ui-1"])
    assert made.render_missing(surface.payload, cache) == [] and len(renderer.jobs) == 3
    assert made.submit(surface.payload, cache, lambda ids: None) is False
    # A revision that changes nothing a poster shows keys the same posters.
    mk.edit({"name": "astro-sequencer-hud", "base_revision": 1, "ops": [], "export": False})
    assert len(renderer.jobs) == 3


def test_the_key_moves_with_the_fragment_the_pack_version_and_the_state():
    ids = {mock_posters.poster_id("a", "ios-26", "1", "empty"), mock_posters.poster_id("b", "ios-26", "1", "empty"),
           mock_posters.poster_id("a", "ios-26", "2", "empty"), mock_posters.poster_id("a", "ios-26", "1", "error"),
           mock_posters.poster_id("a", "web-saas", "1", "empty"), mock_posters.poster_id("a", "ios-26", "1", "empty", "expanded")}
    assert len(ids) == 6


def test_with_the_worker_down_the_card_falls_back_to_its_text_and_no_poster_is_served(mk, monkeypatch):
    monkeypatch.setitem(server._mock_state, "worker", mock_posters.PosterWorker(None))
    mk.render(render_args(case("crafted_coordinator_threads")))
    snapshot = mk.gw.events("ui.surface.snapshot")[-1]["surface"]
    assert snapshot["payload"]["poster_status"] == "unavailable" and snapshot["payload"]["posters"] == []
    assert snapshot["fallback_text"].startswith("Coordinator threads: 3 running")
    surface = mk.stored()
    refused = mk.gw.call("ui.mock.poster.get", surface_id=surface.surface_id, poster_id="p_" + "0" * 32)
    assert refused["error"]["data"]["reason"] == "poster_unavailable"
    assert not mk.gw.events("ui.mock.posters")


def test_a_failing_renderer_leaves_the_text_fallback(mk, monkeypatch):
    def broken(job):
        raise OSError("chromium crashed")
    made = mock_posters.PosterWorker(broken)
    monkeypatch.setitem(server._mock_state, "worker", made)
    mk.render(render_args(case("crafted_coordinator_threads")))
    made.join()
    payload = mk.gw.call("ui.surface.get", surface_id=mk.stored().surface_id)["result"]["surface"]["payload"]
    assert payload["poster_status"] == "pending" and payload["posters"] == [] and not mk.gw.events("ui.mock.posters")


def test_the_chromium_runner_hands_the_bundled_page_its_data_and_reads_the_screenshot(tmp_path):
    bundle = tmp_path / "bundle"
    (bundle / "packs").mkdir(parents=True)
    (bundle / mock_posters.POSTER_PAGE).write_text("<!doctype html><script src=poster-data.js></script>", encoding="utf-8")
    (bundle / "packs" / "manifest.json").write_text('{"ios-26": {"version": "1.2"}}', encoding="utf-8")
    seen = tmp_path / "seen.json"
    stand_in = tmp_path / "chromium"
    stand_in.write_text(f"""#!{sys.executable}
import json, sys
from pathlib import Path
from urllib.parse import unquote, urlparse
args = sys.argv[1:]
page = Path(unquote(urlparse(args[-1]).path))
data = (page.parent / "poster-data.js").read_text()
out = next(a.split("=", 1)[1] for a in args if a.startswith("--screenshot="))
Path({str(seen)!r}).write_text(json.dumps({{"args": args, "data": data}}))
Path(out).write_bytes({PNG!r})
""", encoding="utf-8")
    stand_in.chmod(stand_in.stat().st_mode | stat.S_IEXEC)
    runner = mock_posters.ChromiumRenderer(str(stand_in), bundle)
    job = mock_posters.PosterJob("p_" + "1" * 32, [{"tag": "p", "attrs": {"data-mid": "p"}, "children": ["</script>"]}],
                                 [], "ios-26", "empty")
    assert runner(job) == PNG
    recorded = json.loads(seen.read_text())
    assert "--headless=new" in recorded["args"] and "--host-resolver-rules=MAP * ~NOTFOUND" in recorded["args"]
    assert "--window-size=412,892" in recorded["args"]
    payload = json.loads(recorded["data"].removeprefix("window.HERMES_MOCK_POSTER = ").rstrip(";\n"))
    assert payload == job.page_data()  # a separate script file of JSON: the text is data, never markup
    assert mock_posters.pack_version(bundle, "ios-26") == "1.2" and mock_posters.pack_version(None, "ios-26") == "0"
    assert not (bundle / mock_posters.POSTER_DATA).exists()  # the shared bundle is never written to


def test_no_bundle_means_no_renderer(tmp_path):
    assert mock_posters.default_renderer(tmp_path) is None
