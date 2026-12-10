"""``assist.enrich.eagerness`` (OpenSpec ``assist-service``): it changes only the "How far to go" block,
and level 2 is the guidance an agent gets when the setting is absent."""

from __future__ import annotations

import pytest

from ui_surfaces import guidance

NAMES = {"ui_render", "ui_ask", "canvas_edit", "mock_render", "design_artifact_export"}


def _blocks(text):
    return {block.splitlines()[0]: block for block in text.split("\n\n## ")}


@pytest.mark.parametrize("names", [NAMES, {"ui_render"}])
def test_level_2_is_the_default_guidance(names):
    stock = guidance.prompt_section(names)
    assert guidance.prompt_section(names, eagerness=2) == stock
    assert guidance.prompt_section(names, eagerness="2") == stock  # not a level: the default
    assert guidance.prompt_section(names, eagerness=9) == stock
    assert guidance.escalation_guidance(set(names)) in stock


@pytest.mark.parametrize("level", [0, 1, 3, 4])
def test_other_levels_change_only_how_far_to_go(level):
    stock, changed = _blocks(guidance.prompt_section(NAMES)), _blocks(guidance.prompt_section(NAMES, eagerness=level))
    assert stock.keys() == changed.keys()
    assert [head for head in stock if stock[head] != changed[head]] == ["How far to go"]


def test_what_each_level_says():
    text_only, reserved, stock, eager, showcase = (guidance.escalation_guidance(NAMES, level) for level in range(5))
    assert text_only == guidance.ESCALATION_TEXT_ONLY and "Chart, Diagram, Table" not in text_only
    # "Do not wait to be asked" starts at 2; it sits before level 0 of the ladder.
    assert guidance.ESCALATION_PROACTIVE not in text_only and guidance.ESCALATION_PROACTIVE not in reserved
    assert stock == reserved.replace("0. Text only", guidance.ESCALATION_PROACTIVE + "0. Text only")
    assert eager == stock + "\n" + guidance.ESCALATION_EAGER_NOTE
    assert showcase == (eager + "\n" + guidance.ESCALATION_SHOWCASE_NOTE).replace(
        "at most two cards in a reply", "at most three cards in a reply")
    assert len({stock, text_only, reserved, eager, showcase}) == 5


def test_the_card_budget_is_two_and_three_only_at_showcase():
    for level in range(4):
        assert "One purpose per card, and at most two cards in a reply." in guidance.escalation_guidance(NAMES, level)
    assert "at most three cards in a reply" in guidance.escalation_guidance(NAMES, 4)
    assert "about one phone screen" in guidance.card_budget(4)


@pytest.mark.parametrize("level", range(5))
def test_rules_that_hold_at_every_level(level):
    text = guidance.prompt_section(NAMES, eagerness=level)
    for rule in ("never a chart of blanks or zeros", "Never show an action as done until its tool result confirms it.",
                 "only when a tap replaces a turn the user would otherwise type", "At most three actions per card",
                 "summary states the finding, not the chart type", "Never let colour or tone alone carry meaning"):
        assert rule in text
    # The action rule follows the rule that a tap is untrusted input.
    cards = guidance.SURFACES_GUIDANCE
    assert cards.index("which still needs its usual confirmation.") < cards.index("Add a Button, DecisionCard")
    assert cards.index("Add a Button, DecisionCard") < cards.index("In coordinator mode")


def test_no_surface_tools_means_no_guidance_at_any_level():
    assert all(guidance.prompt_section({"read_file"}, eagerness=level) == "" for level in range(5))
