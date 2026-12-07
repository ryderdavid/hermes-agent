"""The "Honest numbers" and "Diagrams, sequences and walkthroughs" guidance (openspec hermes-catalog-v1-1,
requirement "The agent is told the honesty and diagram rules"; design C3-D10; tasks 8.1).

The fixtures pin each rule to the prompt text the model receives; they do not run a model. Sections are
chosen from the agent's tool names, so each case names the tools it has.
"""

from __future__ import annotations

import socket

import pytest

from ui_surfaces import a2ui
from ui_surfaces.guidance import (
    DIAGRAM_CANVAS_LINE, DIAGRAM_NO_CANVAS_LINE, ESCALATION_CANVAS_NOTE, HONEST_NUMBERS_GUIDANCE, diagram_guidance,
    prompt_section,
)

CARDS = ["ui_render", "ui_ask"]
PROMPT = prompt_section(CARDS)
WITH_CANVAS = prompt_section([*CARDS, "canvas_edit"])
HEADINGS = ("## Honest numbers", "## Diagrams, sequences and walkthroughs")


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def refuse(*_args, **_kwargs):
        raise AssertionError("guidance tests open no sockets")
    monkeypatch.setattr(socket.socket, "connect", refuse)


# (case, phrases that must be in the prompt of a session with the card tools)
FIXTURES = [
    ("provenance: when each value applies", [
        "provenance: measured only for values you read or computed exactly", "estimated for a forecast",
        "illustrative for numbers made up to show a shape", "If unsure, it is not measured"]),
    ("unit, one rule with no empty case", ["unit: short", "\"count\" for counts", "\"%\" or \"ratio\" for ratios"]),
    ("as_of: a time or a short label", ["as_of: the ISO 8601 time the values were read", "\"model, 2026-12\""]),
    ("forecast beside history, with an interval", [
        "measured history beside an estimated forecast", "point interval {lo, hi}", "series level (0.9 for 90%)",
        "never on illustrative data"]),
    ("data that fits no chart -> Table", [
        "all numbers or all text", "at most 12 slices", "Values that fit no chart go in a Table",
        "an unfit chart is refused"]),
    ("time order -> Sequence, structure -> Diagram", [
        "Structure (what connects to what) is a Diagram", "Order in time", "is a Sequence",
        "never force it into a Diagram's layers"]),
    ("Sequence refused for a catalog-1 viewer -> Diagram or Table", [
        "Sequence is new in catalog 1.1", "the app draws catalog 1 only", "draw a Diagram or a Table of the steps"]),
    ("walkthrough -> frames, not more cards", [
        "give it frames (up to 12 steps", "instead of drawing a card per step", "nothing is sent"]),
    ("diagram update keeps its layout; relayout only on request", [
        "update it under the same name: nodes already drawn keep their places",
        "relayout=true only when the user asks to tidy it up"]),
    ("diagram caps: 200 nodes, opened in the canvas over 40", [
        "A Diagram holds up to 200 nodes", "over 40, the app shows it as a card that opens it in the canvas",
        "Past 200 nodes, or when one over 40 is refused because the app draws catalog 1 only"]),
]


@pytest.mark.parametrize("case,phrases", FIXTURES, ids=[c for c, _ in FIXTURES])
def test_guidance_fixture(case, phrases):
    for prompt in (PROMPT, WITH_CANVAS):
        for phrase in phrases:
            assert phrase in prompt, (case, phrase)


def test_surface_tools_present_the_prompt_holds_both_blocks():
    for names in (["ui_render"], CARDS, [*CARDS, "canvas_edit", "mock_render", "design_artifact_export"]):
        prompt = prompt_section(names)
        for heading in HEADINGS:
            assert prompt.count(heading) == 1, (names, heading)
        assert prompt.index("## How far to go") < prompt.index(HEADINGS[0]) < prompt.index(HEADINGS[1])


def test_surface_tools_absent_neither_block_is_in_the_prompt():
    for names in (None, ["terminal"], ["ui_ask"], ["canvas_edit"], ["mock_render", "mock_edit"],
                  ["design_artifact_export", "mcp__open_design__write_file", "mcp__open_design__create_artifact"]):
        prompt = prompt_section(names)
        for heading in HEADINGS:
            assert heading not in prompt, (names, heading)
        assert "provenance" not in prompt and "Sequence" not in prompt, names


def test_a_graph_over_40_nodes_goes_to_the_canvas_only_when_there_is_one():
    assert diagram_guidance({"ui_render", "canvas_edit"}).endswith(DIAGRAM_CANVAS_LINE)
    assert DIAGRAM_CANVAS_LINE in WITH_CANVAS and DIAGRAM_NO_CANVAS_LINE not in WITH_CANVAS
    assert DIAGRAM_NO_CANVAS_LINE in PROMPT and DIAGRAM_CANVAS_LINE not in PROMPT and "canvas_edit" not in PROMPT
    assert "say in text what was left out" in PROMPT
    assert ESCALATION_CANVAS_NOTE in WITH_CANVAS  # the ladder's line stays as it was


def test_the_40_node_rule_matches_what_the_gateway_says_to_a_catalog_1_viewer():
    """The guidance promises that a Diagram over 40 nodes is refused only for an app on catalog 1, saying so."""
    nodes = ", ".join(f'{{id: "n{index}", label: "N{index}"}}' for index in range(41))
    card = f'root = Diagram([{nodes}], [{{from: "n0", to: "n1"}}], "41 stages.")'
    a2ui.compile_surface(card, surface_id="s_aaaaaaaaaaaa")  # catalog 1.1 takes it
    with pytest.raises(a2ui.A2uiError) as refused:
        a2ui.compile_surface(card, surface_id="s_aaaaaaaaaaaa", catalog_id=a2ui.HERMES_V1_CATALOG_ID)
    assert "catalog 1 only" in refused.value.messages[0] and "say in text what was left out" in refused.value.messages[0]


def test_the_blocks_stay_short():
    assert len(HONEST_NUMBERS_GUIDANCE.encode()) < 1200
    for names in ({"ui_render"}, {"ui_render", "canvas_edit"}):
        assert len(diagram_guidance(names).encode()) < 1200


def test_the_sequence_rule_matches_what_the_gateway_says_to_a_catalog_1_viewer():
    """The guidance promises a refusal naming a Diagram or a Table; the gateway's refusal must say so."""
    card = ('root = Sequence([{id: "app", label: "App"}, {id: "gw", label: "Gateway"}], '
            '[{from: "app", to: "gw", label: "prompt"}], "The app sends a prompt to the gateway.")')
    a2ui.compile_surface(card, surface_id="s_aaaaaaaaaaaa")  # catalog 1.1 draws it
    with pytest.raises(a2ui.A2uiError) as refused:
        a2ui.compile_surface(card, surface_id="s_aaaaaaaaaaaa", catalog_id=a2ui.HERMES_V1_CATALOG_ID)
    assert "catalog 1 only" in refused.value.messages[0] and "a Diagram or a Table" in refused.value.messages[0]


def test_the_mcp_bridge_sends_the_same_blocks():
    """The surface MCP bridge reuses the native guidance, so an ACP agent is told the same rules."""
    from agent.transports import surface_mcp_bridge as bridge_mod

    text = bridge_mod.instructions(bridge_mod.Scope(kind="chat", agent=None, tools=("ui_render", "ui_ask")),
                                   "direct_json")
    assert HONEST_NUMBERS_GUIDANCE in text and diagram_guidance({"ui_render", "ui_ask"}) in text
