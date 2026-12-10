"""The 13 MockStudio lint rules (openspec mock-studio design MS3 with the owner's MS3a decisions; tasks 2.2).

The shared fixtures are the oracle: each lint-rule fixture fails exactly its rule (naming the fixture's
``data-mid`` values), the generic slop fails the nine rules tasks 2.2 lists, and the crafted fragments and
the control pass all 13.
"""

import json
import time
from pathlib import Path

import pytest

from ui_surfaces import mock, slop_linter
from ui_surfaces.mock_colors import hue_of

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "mock_studio"
MANIFEST = json.loads((FIXTURES / "manifest.json").read_text(encoding="utf-8"))
LINTED = [case for case in MANIFEST["cases"] if case["expect"]["result"] in ("accept", "refuse_lint")]


def _lint_case(case, **over):
    fragment = mock.parse_fragment((FIXTURES / case["fragment"]["html"]).read_text(encoding="utf-8"),
                                   (FIXTURES / case["fragment"]["css"]).read_text(encoding="utf-8"),
                                   pack=case["tool_args"]["pack"])
    options = {"pack": case["tool_args"]["pack"], "targets": case["tool_args"]["targets"], **over}
    return slop_linter.lint(fragment.tree, fragment.rules, **options)


def _case(case_id):
    return next(case for case in MANIFEST["cases"] if case["id"] == case_id)


def _lint(html, css="", pack="android-m3e", **over):
    fragment = mock.parse_fragment(html, css, pack=pack)
    return {finding.rule: finding.mids for finding in slop_linter.lint(fragment.tree, fragment.rules, pack=pack, **over)}


@pytest.mark.parametrize("case", LINTED, ids=lambda case: case["id"])
def test_each_fixture_fails_exactly_the_rules_its_manifest_lists(case):
    got = [(finding.rule, sorted(finding.mids)) for finding in _lint_case(case)]
    assert got == [(failure["rule"], sorted(failure["mids"])) for failure in case["expect"].get("failures", [])]


def test_the_rule_ids_and_texts_are_the_thirteen_of_the_manifest():
    assert list(slop_linter.RULES) == list(MANIFEST["lint_rules"])
    finding = _lint_case(_case("slop_07_generic_title"))[0]
    assert finding.as_dict() == {"rule": "SLOP-07", "text": slop_linter.RULES["SLOP-07"], "mids": ["title"]}


def test_the_spec_generic_dashboard_scenario_is_listed_together():
    rules = [finding.rule for finding in _lint_case(_case("generic_slop"))]
    assert {"SLOP-01", "SLOP-02", "SLOP-04", "SLOP-07"} <= set(rules)


def test_a_waived_rule_is_skipped_and_only_that_rule():
    case = _case("generic_slop")
    rules = [finding.rule for finding in _lint_case(case, waived=["SLOP-01", "REQ-2"])]
    assert "SLOP-01" not in rules and "REQ-2" not in rules and "SLOP-07" in rules and len(rules) == 7


BUTTON = ('<header class="pk-chrome" data-mid="bar"><h1 data-mid="title">Guide camera</h1>'
          '<button class="pk-button small" data-mid="go">Calibrate</button></header>')


@pytest.mark.parametrize("targets, fails", [(["macos-26"], False), (["web-saas"], False), (["ios-26"], True),
                                            (["android-m3e"], True), (["macos-26", "ios-26"], True)])
def test_slop_08_uses_the_floors_of_the_target_packs_only(targets, fails):
    found = _lint(BUTTON, ".small { min-height: 40px; }", pack="macos-26", targets=targets)
    assert ("SLOP-08" in found) is fails
    if fails:
        assert found["SLOP-08"] == ["go"]


def test_slop_08_reads_units_and_ignores_relative_sizes():
    assert "SLOP-08" in _lint(BUTTON, ".small { height: 2em; }", targets=["android-m3e"])  # 32px
    assert "SLOP-08" not in _lint(BUTTON, ".small { height: 3.5em; width: 100%; }", targets=["android-m3e"])
    assert "SLOP-08" not in _lint(BUTTON, "h1 { height: 12px; }", targets=["android-m3e"])  # not interactive


@pytest.mark.parametrize("pack, fails", [("ios-26", False), ("macos-26", False), ("android-m3e", True), ("web-saas", True)])
def test_slop_04_allows_glass_only_on_chrome_in_the_glass_packs(pack, fails):
    assert ("SLOP-04" in _lint(BUTTON, ".pk-chrome { backdrop-filter: blur(20px); }", pack=pack)) is fails
    assert _lint(BUTTON, "h1 { backdrop-filter: blur(20px); }", pack="ios-26")["SLOP-04"] == ["title"]


def test_slop_05_refuses_offsets_on_an_ancestor_of_the_nav():
    html = '<main class="shell" data-mid="shell"><nav class="pk-nav" data-mid="nav"><a href="#a" data-mid="a">A</a></nav></main>'
    assert _lint(html, ".shell { top: 0; }")["SLOP-05"] == ["shell"]
    assert "SLOP-05" not in _lint(html, ".shell { position: relative; }")


def test_slop_09_counts_hue_families_and_ignores_greys_and_pack_variables():
    two = ".a { color: #2f6db5; } .b { color: #245a96; border-color: #777; background: var(--pk-status-error); }"
    assert "SLOP-09" not in _lint(BUTTON, two)
    assert _lint(BUTTON, ".a { color: rgb(47 109 181); } .b { color: hsl(20deg 90% 40%); }")["SLOP-09"] == []
    assert "SLOP-09" in _lint(BUTTON, ".a { color: steelblue; } .b { color: tomato; }")
    assert hue_of("white") is None and hue_of("transparent") is None and hue_of("solid") is None
    assert round(hue_of("#f00")) == 0 and round(hue_of("hsl(0.5turn, 50%, 50%)")) == 180


def test_slop_10_follows_inheritance_and_the_120_character_rule():
    long = "x " * 70
    html = (f'<section class="panel" data-mid="panel"><p data-mid="p">Short.</p><div data-mid="d">{long}</div>'
            '<h2 data-mid="h">Short heading</h2></section>')
    assert _lint(html, ".panel { text-align: center; }")["SLOP-10"] == ["p", "d"]
    assert "SLOP-10" not in _lint(html, ".panel { text-align: center; } p, div { text-align: start; }")


def test_emoji_and_pictographs_in_text_or_attributes_fail_slop_01():
    assert _lint('<p data-mid="p">Ready ✅</p>')["SLOP-01"] == ["p"]
    assert _lint('<button aria-label="🔍 Search" data-mid="b">Search</button>')["SLOP-01"] == ["b"]
    assert "SLOP-01" not in _lint('<p data-mid="p">Plain text → arrows are fine, 21:16</p>')


def test_the_pictograph_table_agrees_with_unicode_where_the_regex_module_is_present():
    regex = pytest.importorskip("regex")
    pattern = regex.compile(r"\p{Extended_Pictographic}")
    for code in [*range(0x00A0, 0x3300), *range(0x1F000, 0x1FB00)]:
        char = chr(code)
        assert bool(slop_linter._PICTOGRAPHIC_RE.match(char)) == bool(pattern.match(char)), hex(code)


def _four_hundred() -> tuple[str, str]:
    """400 elements and a 60-rule stylesheet shaped like the crafted fixtures': mostly class selectors, some
    descendant and child selectors, a pseudo-class."""
    rows = "".join(
        f'<li class="pk-row k{n % 50}" data-mid="r{n}"><span class="name" data-mid="r{n}n">Runner {n} on the build '
        f'rack</span><span class="job" data-mid="r{n}j">Job {4000 + n}</span><time data-mid="r{n}t">21:{n % 60:02d}'
        '</time></li>' for n in range(99))
    html = (f'<main class="pool" data-mid="main"><h1 data-mid="title">Runners</h1><ul data-mid="list">{rows}</ul>'
            '<footer data-mid="foot">Rack B</footer></main>')
    css = "".join(f".k{n} {{ color: var(--pk-primary); padding: {n}px; }}\n" for n in range(50))
    css += "".join(f".pool .k{n} .name, .k{n} > time:last-child {{ font-weight: 600; }}\n" for n in range(10))
    return html, css


def test_the_linter_runs_under_20_ms_on_a_400_element_fragment():
    html, css = _four_hundred()
    fragment = mock.parse_fragment(html, css, pack="android-m3e")
    assert len(mock.mids(fragment.tree)) == 400
    best = float("inf")
    for _ in range(10):  # the best of ten: a busy runner slows some runs, never all of them
        started = time.perf_counter()
        slop_linter.lint(fragment.tree, fragment.rules, pack="android-m3e")
        best = min(best, time.perf_counter() - started)
    assert best < 0.020, f"{best * 1000:.1f} ms"
