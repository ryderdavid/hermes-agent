"""Reply-form, escalation-ladder and payload-form guidance (openspec surface-guardrails-and-baseline 3.1-3.3).

The fixtures pin the rule each acceptance case depends on to the prompt text the model receives; they do
not run a model. Sections are chosen from the agent's tool names, so each case names the tools it has.
"""

from __future__ import annotations

import json

import pytest
import yaml

from ui_surfaces import a2ui, payload_form
from ui_surfaces.guidance import (
    DIRECT_JSON_GUIDANCE, ESCALATION_CANVAS_NOTE, ESCALATION_NO_KEPT_FORM, EXPRESS_GUIDANCE, MOCK_SPLIT_GUIDANCE,
    MOCK_SPLIT_NO_MOCK_TOOLS, REPLY_FORM_GUIDANCE, SURFACES_GUIDANCE, prompt_section,
)

CARDS = ["ui_render", "ui_ask"]
PROMPT = prompt_section(CARDS)

# (case, phrases that must be in the prompt of a session with the card tools only)
FIXTURES = [
    # 3.1 text first, surfaces for decisions, artifacts on request
    ("slip status -> text", ["Plain text by default", "a slipped date and what it means"]),
    ("simple fact -> no surface", ["a single date or number", "0. Text only: a direct question, a date, a number"]),
    ("hypothetical timeline -> catalog surface with text", [
        "comparison, decision, relationship, sequence or structure clearer than prose",
        "shifted timeline as a Table or Diagram from the catalog", "at least one sentence of text that states its point"]),
    ("briefing only on request", ["only when the user asks for one; never unprompted"]),
    # 3.2 the ladder
    ("direct question -> no surface", ["0. Text only: a direct question"]),
    ("answer first, never behind a tap", ["Answer first, in prose", "states the answer or conclusion, before any card",
                                          "Never hide an answer behind something the user must tap"]),
    ("what-if -> text first, then a card", ["recompute on the device", "For a what-if, state the answer in text first, "
                                            "then add the card"]),
    ("fix one value -> update the existing card", ["call ui_render again with its name: it updates in place",
                                                    "Never draw a near-duplicate card"]),
    ("UI mock without mock tools -> text", ["There are no UI mock tools here: describe a requested app screen in text",
                                             "never draw an HTML page unasked"]),
    ("lowest level that serves", ["go only as far as the request needs"]),
]


@pytest.mark.parametrize("case,phrases", FIXTURES, ids=[c for c, _ in FIXTURES])
def test_guidance_fixture(case, phrases):
    for phrase in phrases:
        assert phrase in PROMPT, (case, phrase)


def test_the_ladder_names_all_six_levels_in_order():
    starts = [PROMPT.index(f"\n{level}. ") for level in range(6)]
    assert starts == sorted(starts)


def test_level_four_names_only_the_kept_forms_the_session_can_make():
    assert ESCALATION_NO_KEPT_FORM in PROMPT and "mock_render" not in PROMPT and "canvas_edit" not in PROMPT
    with_canvas = prompt_section([*CARDS, "canvas_edit"])
    assert "4. Something kept: the canvas.\n" in with_canvas and ESCALATION_CANVAS_NOTE in with_canvas
    assert ESCALATION_CANVAS_NOTE not in PROMPT
    everything = prompt_section([*CARDS, "canvas_edit", "mock_render", "mock_edit", "design_artifact_export"])
    assert "4. Something kept: the canvas, a UI mock, a durable document.\n" in everything


def test_a_mock_request_with_mock_tools_goes_to_mock_studio_and_a_briefing_stays_a_document():
    prompt = prompt_section([*CARDS, "mock_render", "mock_edit"])
    assert MOCK_SPLIT_GUIDANCE in prompt and MOCK_SPLIT_NO_MOCK_TOOLS not in prompt
    for phrase in ("is a UI mock: mock_render", "paired with text", "A briefing, one-pager or deck is a durable "
                   "document, never a mock", "A comparison, decision, structure or set of numbers stays a card"):
        assert phrase in prompt, phrase


def test_no_surface_tools_no_guidance():
    assert prompt_section(["terminal"]) == ""
    assert "## How far to go" not in prompt_section(["terminal", "mock_render"])  # the mock section only
    assert "## How far to go" not in prompt_section(["canvas_edit"])


def test_section_order_and_size():
    order = [SURFACES_GUIDANCE, DIRECT_JSON_GUIDANCE, REPLY_FORM_GUIDANCE, "## How far to go"]
    assert [PROMPT.index(text) for text in order] == sorted(PROMPT.index(text) for text in order)
    assert len(REPLY_FORM_GUIDANCE.encode()) < 1200
    ladder = PROMPT[PROMPT.index("## How far to go"):PROMPT.index("## Honest numbers")]
    # 1800: the proactive line and the card budget (openspec assist-service) joined the default ladder.
    assert len(ladder.encode()) < 1800 and len(DIRECT_JSON_GUIDANCE.encode()) < 1024


# --- 3.3 payload form per provider ---------------------------------------------------------------------

def test_every_cloud_model_defaults_to_express_and_a_local_one_to_direct_json():
    for provider in ("anthropic", "claude-subscription-directsdk-experimental", "OpenAI-Codex", "antigravity",
                     "openrouter", None):
        assert payload_form.resolve(provider, None) == payload_form.EXPRESS, provider
    assert payload_form.resolve("lmstudio", {}, local=True) == payload_form.DIRECT_JSON


def test_a_config_entry_wins_over_the_default_and_anything_but_express_is_direct_json():
    assert payload_form.resolve("openai-codex", {"openai-codex": "direct_json"}) == payload_form.DIRECT_JSON
    assert payload_form.resolve("anthropic", {"Anthropic": " Direct_JSON "}) == payload_form.DIRECT_JSON
    assert payload_form.resolve("openai-codex", {"openai-codex": "fastest"}) == payload_form.DIRECT_JSON
    assert payload_form.resolve("lmstudio", {"LMStudio": " Express "}, local=True) == payload_form.EXPRESS
    assert payload_form.resolve("anthropic", {"openai-codex": "direct_json"}) == payload_form.EXPRESS  # not its entry
    assert payload_form.resolve("anthropic", {"anthropic": None}) == payload_form.EXPRESS  # an empty entry is none
    assert payload_form.resolve(None, {"": "direct_json"}) == payload_form.EXPRESS


def test_antigravity_names_are_aliases_and_its_own_name_wins():
    """A chat runs as ``antigravity``, a thread as ``antigravity-acp``: an entry under any of Antigravity's names
    counts for both, and the name the agent runs under wins over an alias (hermes-agent-dc5.38)."""
    for key in ("antigravity", "antigravity-acp", "agy", " Antigravity-ACP "):
        for provider in ("antigravity", "antigravity-acp", "agy"):
            assert payload_form.resolve(provider, {key: "direct_json"}) == payload_form.DIRECT_JSON, (key, provider)
    both = {"antigravity": "express", "antigravity-acp": "direct_json"}
    assert payload_form.resolve("antigravity", both) == payload_form.EXPRESS
    assert payload_form.resolve("antigravity-acp", both) == payload_form.DIRECT_JSON
    assert payload_form.resolve("agy", both) == payload_form.EXPRESS  # the canonical name before other aliases
    assert payload_form.resolve("anthropic", {"antigravity-acp": "direct_json"}) == payload_form.EXPRESS


def test_the_table_is_read_from_config(tmp_path, monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    local = SimpleNamespace(provider="lmstudio", base_url="http://127.0.0.1:1234/v1", requested_provider="")
    assert payload_form.for_provider("openai-codex") == payload_form.EXPRESS  # no table at all: the default
    assert payload_form.for_agent(local) == payload_form.DIRECT_JSON
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(
        {"ui_surfaces": {"payload_forms": {"openai-codex": "direct_json", "lmstudio": "express"}}}), encoding="utf-8")
    assert payload_form.for_provider("openai-codex") == payload_form.DIRECT_JSON
    assert payload_form.for_agent(local) == payload_form.EXPRESS
    assert payload_form.for_provider("anthropic") == payload_form.EXPRESS


def test_the_guidance_asks_for_the_form_it_is_given():
    assert DIRECT_JSON_GUIDANCE in PROMPT and EXPRESS_GUIDANCE not in PROMPT  # the default
    express = prompt_section(CARDS, payload_form=payload_form.EXPRESS)
    assert EXPRESS_GUIDANCE in express and DIRECT_JSON_GUIDANCE not in express
    assert prompt_section(CARDS, payload_form="bogus") == PROMPT
    assert "as Direct JSON" in DIRECT_JSON_GUIDANCE and "in A2UI Express" in EXPRESS_GUIDANCE


def test_the_direct_json_example_in_the_guidance_is_a_valid_card():
    example = DIRECT_JSON_GUIDANCE[DIRECT_JSON_GUIDANCE.index("[{"):]
    compiled = a2ui.compile_surface(example, surface_id="s_aaaaaaaaaaaa")
    assert [c["component"] for c in a2ui._components(compiled.messages)] == ["Card", "Metric"]


def test_either_form_is_accepted_whatever_the_provider_was_told(tmp_path, monkeypatch):
    """A provider told Direct JSON that writes Express still gets its card: compiling never asks the table."""
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    assert payload_form.for_provider("openrouter", local=True) == payload_form.DIRECT_JSON
    express = 'root = Card(Metric("Sum", formatNumber(add($/a, 3)), provenance="measured", unit="count", as_of="now"))'
    from_express = a2ui.compile_surface(express, surface_id="s_aaaaaaaaaaaa", data={"a": 2})
    direct = json.dumps(from_express.messages)
    assert a2ui.compile_surface(direct, surface_id="s_aaaaaaaaaaaa").messages == from_express.messages
