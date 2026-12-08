"""Vega-Lite views through ``ui_render`` (openspec hermes-catalog-v1-1, C3-D9a, task 7.6; docs/ui-surfaces.md
sections 1, 2, 7 and 10): a viewer that advertised renderer ``vega_lite`` is sent a ``vega_lite`` envelope, a
refused spec gives the model the check's reason, a viewer without it gets the fallback text, a local model gets
nothing, and the prompt's Vega-Lite section is there only when a viewer advertised the renderer.

Real dispatch, store and check; the fixtures under ``vega_lite_render/`` are the ones the app replays."""

import json
from types import SimpleNamespace

import pytest

from tests.tui_gateway import test_ui_surfaces as surface_tests
from tests.ui_surfaces.conftest import load
from tui_gateway import server
from tui_gateway.contracts.registry import METHODS, check_result
from ui_surfaces import vega_lite
from ui_surfaces.guidance import VEGA_LITE_GUIDANCE, prompt_section

gw = surface_tests.gw  # the fixture of the surface tests
VALID = load("vega_lite_render/valid_view.json")
FALLBACK = load("vega_lite_render/fallback_no_vega_lite_viewer.json")
CAPABLE, A2UI_ONLY = VALID["viewer_surfaces"], FALLBACK["viewer_surfaces"]
LM_STUDIO = {"provider": "lmstudio", "base_url": "http://127.0.0.1:1234/v1"}
CLOUD = {"provider": "openrouter", "base_url": "https://openrouter.ai/api/v1"}
# What a stored surface's id, conversation and times make different from the golden envelope.
_VARIES = ("surface_id", "created_at", "updated_at", "message_id")


@pytest.fixture(autouse=True)
def _no_config_overrides(monkeypatch):
    """The owner's config is never read: no ``local:`` key, no payload-form table."""
    monkeypatch.setattr("hermes_cli.config.load_config_readonly", dict)


def _snapshots(gw) -> list[dict]:
    return [payload["surface"] for event, _sid, payload in gw.emitted if event == "ui.surface.snapshot"]


def _same(envelope: dict) -> dict:
    return {key: value for key, value in envelope.items() if key not in _VARIES}


def test_a_capable_viewer_is_sent_a_vega_lite_envelope(gw):
    gw.advertise(surfaces=CAPABLE)

    result = gw.render(VALID["tool_args"])

    assert "error" not in result and result["viewer_can_draw"] is True and result["actions"] == []
    [sent] = _snapshots(gw)
    assert _same(sent) == _same(VALID["envelope"])  # the golden the app replays
    assert sent["renderer"] == "vega_lite" and sent["renderer_version"] == "5" and "catalog_id" not in sent
    assert sent["payload"] == json.loads(VALID["tool_args"]["vega_lite"])  # the wrapper, as written
    assert sent["size_hint"] == {"v": 1, "blocks": [{"kind": "chart", "aspect": 1.5}]}
    stored = gw.store.find_by_name("chat", "bench_heatmap")
    assert (stored.renderer, stored.revision, stored.actions) == ("vega_lite", 1, ())
    got = gw.call("ui.surface.get", surface_id=stored.surface_id)["result"]
    check_result(METHODS["ui.surface.get"], got)
    assert _same(got["surface"]) == _same(sent)

    # The same name again is the next revision of the same surface.
    again = gw.render(VALID["tool_args"], tool_call_id="call_2", title="Median time, again")
    assert again["surface_id"] == stored.surface_id and again["revision"] == 2


@pytest.mark.parametrize("name", ["invalid_remote_data", "invalid_missing_provenance"])
def test_a_refused_spec_gives_the_model_the_checks_reason_and_nothing_is_stored(gw, name):
    fixture = load(f"vega_lite_render/{name}.json")
    gw.advertise(surfaces=fixture["viewer_surfaces"])

    result = gw.render(fixture["tool_args"])

    assert result == fixture["expect"]["tool_result"]
    assert gw.store.find_by_name("chat", "bench_heatmap") is None and _snapshots(gw) == []


@pytest.mark.parametrize("over, reason", [
    ({"a2ui": 'root = Text("x")'}, "invalid_arguments"),
    ({"vega_lite": "{not json"}, "invalid_spec"),
])
def test_a_call_that_mixes_forms_or_is_not_json_is_refused(gw, over, reason):
    gw.advertise(surfaces=CAPABLE)
    assert gw.render(VALID["tool_args"], **over)["reason"] == reason
    assert _snapshots(gw) == []


def test_a_name_another_renderer_holds_is_not_taken_over(gw):
    gw.advertise(surfaces=CAPABLE)
    card = surface_tests.METRIC
    gw.render({**card, "name": "bench_heatmap"})

    result = gw.render(VALID["tool_args"], tool_call_id="call_2")

    assert result["reason"] == "name_in_use"
    assert gw.store.find_by_name("chat", "bench_heatmap").renderer == "a2ui"


def test_a_viewer_without_vega_lite_gets_the_fallback_text(gw):
    gw.advertise(surfaces=A2UI_ONLY)

    result = gw.render(FALLBACK["tool_args"])

    assert result["viewer_can_draw"] is False and "No attached app can draw it" in result["message"]
    [sent] = _snapshots(gw)
    assert _same(sent) == _same(FALLBACK["client_case"]["envelope"])
    assert sent["fallback_text"] == FALLBACK["tool_args"]["fallback_text"]
    assert not server._surface_vega_lite_offered("ui-1")  # and its agent is not told about Vega-Lite


def test_a_local_model_gets_nothing(gw, monkeypatch):
    gw.advertise(surfaces=CAPABLE)
    # Built for a local model: no Vega-Lite mark (nor the surface tools).
    assert server._surface_vega_lite_offered("ui-1", CLOUD) is True
    assert server._surface_vega_lite_offered("ui-1", LM_STUDIO) is False
    captured: list = []
    monkeypatch.setattr("run_agent.AIAgent", lambda **kwargs: captured.append(kwargs) or SimpleNamespace(**kwargs))
    monkeypatch.setattr(server, "_load_cfg", dict)
    monkeypatch.setattr(server, "_load_enabled_toolsets", lambda platform=None: ["file"])
    built = []
    for runtime in (LM_STUDIO, CLOUD):
        monkeypatch.setattr(server, "_resolve_agent_model_runtime", lambda *_a, r=runtime: ("m", dict(r)))
        built.append(server._make_agent("ui-1", "chat"))
    assert [agent._surface_vega_lite for agent in built] == [False, True]
    assert "ui_surfaces" not in built[0].enabled_toolsets

    # A turn a fallback moved onto a local model: refused before anything is checked, stored or sent.
    gw.sessions["ui-1"]["agent"] = SimpleNamespace(**LM_STUDIO, requested_provider="lmstudio")
    result = gw.render(VALID["tool_args"])
    assert result["reason"] == "local_model"
    assert gw.store.find_by_name("chat", "bench_heatmap") is None and _snapshots(gw) == []


def test_the_vega_lite_guidance_is_there_only_when_a_viewer_advertised_it(gw):
    tools = {"ui_render", "ui_ask"}
    assert VEGA_LITE_GUIDANCE in prompt_section(tools, vega_lite=True)
    assert VEGA_LITE_GUIDANCE not in prompt_section(tools)
    assert prompt_section(set(), vega_lite=True) == ""  # nothing without ui_render
    for words in ("Chart cannot express", "heatmap", "facets", "brushing", "vega_lite argument",
                  "{provenance, unit, as_of, spec}", "simple line, bar, scatter or pie series stays a catalog Chart"):
        assert words in VEGA_LITE_GUIDANCE, words
    assert len(VEGA_LITE_GUIDANCE.encode()) < 1024

    gw.advertise(surfaces=A2UI_ONLY)
    assert not server._surface_vega_lite_offered("ui-1")
    gw.advertise(surfaces=CAPABLE)
    assert server._surface_vega_lite_offered("ui-1")


def test_brushing_is_taught_and_shown_on_the_default_pointer_events():
    """A finger dragging on a phone fires pointer and touch events, never mousedown or mousemove, so a brush on
    ``[mousedown, mouseup] > mousemove`` never moves: the guidance and the brushing fixture use the default
    interval selection (hermes-agent-dc5.39)."""
    assert 'interval selection and no "on"' in VEGA_LITE_GUIDANCE and "pointer events" in VEGA_LITE_GUIDANCE
    spec = load("vega_lite/valid_brush_datasets.json")["payload"]["spec"]
    (brush,) = [p["select"] for p in spec["params"] if isinstance(p.get("select"), dict)
                and p["select"].get("type") == "interval"]
    assert "on" not in brush, brush
    assert "mouse" not in json.dumps(spec)
    vega_lite.check(load("vega_lite/valid_brush_datasets.json")["payload"])  # still a valid view


def test_the_prompt_asks_the_agent_for_its_mark(monkeypatch):
    """``agent/system_prompt.py`` hands the agent's ``_surface_vega_lite`` to the section."""
    from agent import system_prompt
    seen = []
    monkeypatch.setattr("ui_surfaces.guidance.prompt_section",
                        lambda *a, **kw: seen.append(kw.get("vega_lite")) or "")
    for mark in (True, False, None):
        agent = SimpleNamespace(valid_tool_names={"ui_render"}, provider="openrouter", model="test/model",
                                _task_completion_guidance=False, _parallel_tool_call_guidance=False,
                                _tool_use_enforcement=False, _execution_guidance=False, _oneshot_session=True)
        if mark is not None:
            agent._surface_vega_lite = mark
        monkeypatch.setattr(system_prompt, "_tool_guidance_block", lambda _agent: None)
        monkeypatch.setattr(system_prompt, "_design_deferred_names", lambda _agent: frozenset())
        system_prompt._guidance_parts(agent)
    assert seen == [True, False, False]


def test_the_check_and_the_renderer_agree_on_the_fixture():
    assert vega_lite.check(json.loads(VALID["tool_args"]["vega_lite"])) == VALID["envelope"]["payload"]
    assert vega_lite.size_hint({"spec": {"facet": {}, "spec": {}, "width": 3, "height": 2, "mark": "bar"}}) is None
    assert vega_lite.size_hint({"spec": {"mark": "bar"}}) is None
