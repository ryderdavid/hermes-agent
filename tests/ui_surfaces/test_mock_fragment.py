"""The MockStudio fragment parser and sanitizer (openspec mock-studio design MS1, MS2; tasks 2.1).

The shared fixtures in ``tests/fixtures/mock_studio`` are the oracle: every hostile and structural case is
refused with the check (and vector) its manifest names, and every case that reaches the linter parses.
"""

import json
from pathlib import Path

import pytest

from ui_surfaces import mock

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "mock_studio"
MANIFEST = json.loads((FIXTURES / "manifest.json").read_text(encoding="utf-8"))
CLEAN = ('<section class="card" data-mid="card"><h1 data-mid="title">Guide camera</h1>'
         '<p data-mid="body">2 s exposures since 21:02.</p></section>')


def _cases(*kinds):
    return [case for case in MANIFEST["cases"] if case["kind"] in kinds]


def _fragment(case):
    return ((FIXTURES / case["fragment"]["html"]).read_text(encoding="utf-8"),
            (FIXTURES / case["fragment"]["css"]).read_text(encoding="utf-8"))


def _refused(html, css="", pack="ios-26") -> mock.FragmentRefused:
    with pytest.raises(mock.FragmentRefused) as caught:
        mock.parse_fragment(html, css, pack=pack)
    return caught.value


@pytest.mark.parametrize("case", _cases("hostile", "structural"), ids=lambda case: case["id"])
def test_each_hostile_and_structural_fixture_is_refused_with_its_check(case):
    refused = _refused(*_fragment(case), pack=case["tool_args"]["pack"])
    expect = case["expect"]
    assert (refused.check, refused.vector) == (expect["check"], expect["vector"])
    for key in ("mids", "limit", "count", "depth", "length", "limit_bytes", "element", "attribute", "property", "pack"):
        if key in expect:
            assert refused.data[key] == expect[key], key


def test_the_remote_image_refusal_says_only_data_image_urls_are_allowed():
    case = next(case for case in _cases("hostile") if case["vector"] == "url_https")
    assert "data:image" in _refused(*_fragment(case)).message


@pytest.mark.parametrize("case", [c for c in MANIFEST["cases"] if c["expect"]["result"] in ("accept", "refuse_lint")],
                         ids=lambda case: case["id"])
def test_every_fragment_that_reaches_the_linter_parses(case):
    fragment = mock.parse_fragment(*_fragment(case), pack=case["tool_args"]["pack"])
    html = _fragment(case)[0]
    assert len(mock.mids(fragment.tree)) == html.count("data-mid=")
    assert fragment.rules


@pytest.mark.parametrize("value, vector", [
    ("javascript:alert(1)", "url_javascript"), (" JaVaScRiPt:alert(1)", "url_javascript"),
    ("java&#x09;script:alert(1)", "url_javascript"), ("vbscript:msgbox(1)", "url_vbscript"),
    ("http://example.com/a.png", "url_http"), ("https://example.com/a.png", "url_https"),
    ("file:///etc/hosts", "url_file"), ("blob:https://x/1", "url_blob"), ("data:text/html,hi", "url_data_not_image"),
    ("//example.com/a.png", "url_other"), ("a.png", "url_other")])
def test_every_url_but_data_image_and_fragments_is_s1(value, vector):
    refused = _refused(f'<img src="{value}" alt="x" data-mid="pic">')
    assert (refused.check, refused.vector) == ("S1", vector)


def test_data_image_and_fragment_urls_are_allowed():
    fragment = mock.parse_fragment('<a href="#runners" data-mid="nav">Runners</a>'
                                   '<img src="data:image/png;base64,AAAA" alt="Star" data-mid="pic">', "")
    assert [e["attrs"].get("href") or e["attrs"].get("src") for e, _d, _p in mock.iter_elements(fragment.tree)] == [
        "#runners", "data:image/png;base64,AAAA"]


@pytest.mark.parametrize("css, vector", [
    ('.a { background-image: url("https://x/y.png"); }', "css_url"), (".a { background: url(#x); }", "css_url"),
    ('@import url("data:image/png;base64,AA");', "css_import"), ('@font-face { font-family: "X"; }', "css_font_face"),
    (".a { width: expression(1); }", "css_expression"), (".a { behavior: url(#default#time2); }", "css_behavior"),
    (".a { -moz-binding: url(x.xml#b); }", "css_behavior"), (r".a { background: \75 rl(https://x); }", "css_url"),
    (".a { background: image-set('https://x' 1x); }", "css_url")])
def test_css_that_imports_loads_or_evaluates_is_s1(css, vector):
    refused = _refused(CLEAN, css)
    assert (refused.check, refused.vector) == ("S1", vector)


@pytest.mark.parametrize("css, vector", [
    (".a { content: 'x'; }", "css_property_not_allowed"), (".a { --mine: 1px; }", "css_property_not_allowed"),
    (".a { color: var(--mine); }", "css_value_not_allowed"), ("@media (min-width: 600px) { .a { color: red; } }",
                                                              "css_at_rule_not_allowed"),
    (".a { color: red", "css_malformed"), ("{ color: red; }", "css_selector_not_allowed")])
def test_css_outside_the_allowlist_is_s3(css, vector):
    refused = _refused(CLEAN, css)
    assert (refused.check, refused.vector) == ("S3", vector)


@pytest.mark.parametrize("html, vector", [
    ('<p style="color: red" data-mid="p">x</p>', "attribute_not_allowed"),
    ('<p id="x" data-mid="p">x</p>', "attribute_not_allowed"),
    ('<form data-mid="f"><button data-mid="b">Go</button></form>', "element_not_allowed")])
def test_style_id_and_forms_are_outside_the_allowlist(html, vector):
    refused = _refused(html)
    assert (refused.check, refused.vector) == ("S3", vector)


def test_a_style_attribute_that_loads_is_s1_not_s3():
    assert _refused('<p style="background: url(https://x/y.png)" data-mid="p">x</p>').check == "S1"


@pytest.mark.parametrize("html, vector", [
    ('<p data-mid="p" onmouseover="x()">x</p>', "on_attribute"),
    ('<svg viewBox="0 0 1 1" data-mid="s"><a href="javascript:x()" data-mid="l"></a></svg>', "url_svg_href"),
    ('<style data-mid="s">p{}</style>', "style"),
    ('<button formaction="https://x" data-mid="b">Go</button>', "url_https")])
def test_more_s1_vectors(html, vector):
    refused = _refused(html)
    assert (refused.check, refused.vector) == ("S1", vector)


def test_limits_are_counted_exactly_at_the_edge():
    flat = "".join(f'<span data-mid="e{n}">x</span>' for n in range(mock.MAX_ELEMENTS))
    assert len(mock.mids(mock.parse_fragment(flat, "").tree)) == 400
    over = _refused(flat + '<span data-mid="e400">x</span>')
    assert (over.vector, over.data["count"]) == ("too_many_elements", 401)
    deep = "".join(f'<div data-mid="d{n}">' for n in range(32)) + "x" + "</div>" * 32
    mock.parse_fragment(deep, "")
    assert _refused("".join(f'<div data-mid="d{n}">' for n in range(33)) + "</div>" * 33).data["depth"] == 33
    mock.parse_fragment(f'<p data-mid="p">{"x" * 2000}</p>', "")
    assert _refused(f'<p data-mid="p">{"x" * 2001}</p>').data["length"] == 2001


def test_a_mid_must_match_the_pattern_and_be_unique():
    mock.parse_fragment('<p data-mid="a-b_9">x</p>', "")
    assert _refused('<p data-mid="9a">x</p>').vector == "bad_mid_pattern"
    assert _refused(f'<p data-mid="a{"b" * 48}">x</p>').vector == "bad_mid_pattern"
    assert _refused('<p data-mid="a">x</p><p data-mid="a">y</p>').data["mids"] == ["a"]
    assert _refused('<p>x</p>').vector == "missing_mid"


def test_markup_in_text_stays_text_and_entities_are_decoded():
    fragment = mock.parse_fragment('<p data-mid="p">&lt;img src=x onerror=alert(1)&gt; &amp; more</p>', "")
    assert fragment.tree[0]["children"] == ["<img src=x onerror=alert(1)> & more"]
    assert mock.serialize_html(fragment.tree) == '<p data-mid="p">&lt;img src=x onerror=alert(1)&gt; &amp; more</p>'


def test_svg_keeps_its_attribute_case_and_namespace():
    fragment = mock.parse_fragment('<svg viewBox="0 0 10 10" xmlns="http://www.w3.org/2000/svg" data-mid="s">'
                                   '<path d="M0 0L1 1" data-mid="p"/></svg>', "")
    svg = fragment.tree[0]
    assert svg["attrs"] == {"viewBox": "0 0 10 10", "data-mid": "s"} and svg["ns"] == "svg"
    assert svg["children"][0] == {"tag": "path", "attrs": {"d": "M0 0L1 1", "data-mid": "p"}, "children": [], "ns": "svg"}


def test_the_rule_list_keeps_selectors_and_declarations_in_order():
    rules = mock.parse_css("/* note */ .a, .b > span { color: var(--pk-primary); gap: 8px }\ntime { color: #2f6db5; }")
    assert rules == [{"selector": ".a, .b > span", "declarations": [["color", "var(--pk-primary)"], ["gap", "8px"]]},
                     {"selector": "time", "declarations": [["color", "#2f6db5"]]}]
    assert mock.parse_css(mock.serialize_css(rules)) == rules


def test_the_crafted_fixture_round_trips_through_serialization():
    case = next(case for case in MANIFEST["cases"] if case["id"] == "crafted_astro_sequencer_hud")
    fragment = mock.parse_fragment(*_fragment(case), pack="macos-26")
    again = mock.parse_fragment(mock.serialize_html(fragment.tree), mock.serialize_css(fragment.rules), pack="macos-26")
    assert again == fragment
    assert mock.fragment_hash(again.tree, again.rules) == mock.fragment_hash(fragment.tree, fragment.rules)
