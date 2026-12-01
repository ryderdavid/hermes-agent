"""Exact option matching against the advertised configOptions recorded from agy 1.5.21."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from agent.transports.antigravity_acp import AntigravityWorkerError
from agent.transports.antigravity_acp_options import EFFORT_CATEGORY, MODEL_CATEGORY, find_option, match_value

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "antigravity_acp" / "handshake_1_5_21.json"


@pytest.fixture(scope="module")
def options():
    frames = json.loads(FIXTURE.read_text())["frames"]
    new = next(f["frame"]["result"] for f in frames if f["dir"] == "agent->client" and "sessionId" in
               (f["frame"].get("result") or {}))
    return new["configOptions"]


def test_exact_id(options):
    assert match_value(find_option(options, MODEL_CATEGORY), "gemini-4-neon", MODEL_CATEGORY) == "gemini-4-neon"


def test_exact_name_case_and_space_insensitive(options):
    model = find_option(options, MODEL_CATEGORY)
    assert match_value(model, "  gemini 4   NEON ", MODEL_CATEGORY) == "gemini-4-neon"
    assert match_value(find_option(options, EFFORT_CATEGORY), "Extra", EFFORT_CATEGORY) == "xhigh"


@pytest.mark.parametrize("name", ["neon", "carbon", "hydrogen"])
def test_gemini_shorthand_resolves_to_advertised_direct_model(options, name):
    model = find_option(options, MODEL_CATEGORY)
    assert model is not None
    assert match_value(model, f"  Gemini {name.upper()} ", MODEL_CATEGORY) == f"gemini-4-{name}"


def test_alias_never_falls_back_to_another_model():
    option = {"options": [{"value": "gemini-pro-orchestrator-neon", "name": "Orchestrator (Neon)"}]}
    with pytest.raises(AntigravityWorkerError, match="is not advertised"):
        match_value(option, "Gemini Neon", MODEL_CATEGORY)


@pytest.mark.parametrize("value", ["neon", "gemini-4", "Gemini 4 Neon (High)", "max"])
def test_substring_or_unknown_refused_with_options_listed(options, value):
    category = EFFORT_CATEGORY if value == "max" else MODEL_CATEGORY
    with pytest.raises(AntigravityWorkerError) as exc:
        match_value(find_option(options, category), value, category)
    assert "is not advertised" in str(exc.value) and "Advertised:" in str(exc.value)


def test_ambiguous_refused():
    option = {"options": [{"value": "a", "name": "Same"}, {"value": "b", "name": "same"}]}
    with pytest.raises(AntigravityWorkerError, match="matches several"):
        match_value(option, "SAME", MODEL_CATEGORY)
