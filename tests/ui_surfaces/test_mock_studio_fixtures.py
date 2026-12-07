"""The MockStudio fixtures in ``tests/fixtures/mock_studio`` (hermes-android ``openspec/changes/mock-studio``,
task 5.1) are complete, match their manifest, and are what their cases say they are. The app keeps a
byte-identical copy in ``test/fixtures/mock_studio/`` and checks the same manifest.

These tests check the fixtures, not a parser or linter: the mock parser, linter and patch applier
(hermes-agent-dc5.10) replay the cases against the code."""

import hashlib
import importlib.util
import json
import os
import re
from html.parser import HTMLParser
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
FIXTURES = REPO / "tests" / "fixtures" / "mock_studio"
MID = re.compile(r"[a-z][a-z0-9_-]{0,47}\Z")
OPS = {"replace_text": {"mid", "value"}, "set_attr": {"mid", "name", "value"}, "remove_attr": {"mid", "name"},
       "replace_subtree": {"mid", "html"}, "insert_subtree": {"parent_mid", "html"}, "remove": {"mid"},
       "move": {"mid", "parent_mid", "index"}, "set_css": {"css"}}
# Text each hostile fragment must contain, so a fixture cannot lose its vector unnoticed.
NEEDLES = {
    "script": "<script", "iframe": "<iframe", "frame": "<frame ", "object": "<object", "embed": "<embed",
    "link": "<link", "meta": "<meta", "base": "<base", "form_action": "<form action=", "template": "<template",
    "on_attribute": " onclick=", "on_attribute_svg": " onload=", "url_javascript": 'href="javascript:',
    "url_vbscript": 'href="vbscript:', "url_https": 'src="https:', "url_http": 'href="http:', "url_file": 'src="file:',
    "url_blob": 'src="blob:', "url_data_not_image": 'href="data:text/html', "url_svg_href": '<a href="javascript:',
    "css_url": 'url("https:', "css_import": "@import", "css_font_face": "@font-face", "css_expression": "expression(",
    "css_behavior": "behavior:"}
VOID = {"img", "input", "br", "hr", "meta", "link", "base", "embed", "frame"}


class _Fragment(HTMLParser):
    """Elements as (tag, attrs, depth) and text nodes, for checking what a fixture contains."""

    def __init__(self, html: str):
        super().__init__(convert_charrefs=True)
        self.elements: list[tuple[str, dict, int]] = []
        self.texts: list[str] = []
        self._depth = 0
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        self.elements.append((tag, {k: v or "" for k, v in attrs}, self._depth + 1))
        if tag not in VOID:
            self._depth += 1

    def handle_startendtag(self, tag, attrs):
        self.elements.append((tag, {k: v or "" for k, v in attrs}, self._depth + 1))

    def handle_endtag(self, tag):
        self._depth -= 1

    def handle_data(self, data):
        self.texts.append(data)

    def mids(self) -> list[str]:
        return [attrs["data-mid"] for _, attrs, _ in self.elements if "data-mid" in attrs]


def _manifest() -> dict:
    return json.loads((FIXTURES / "manifest.json").read_text(encoding="utf-8"))


def _read(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _cases(kind: str | None = None) -> list[dict]:
    return [case for case in _manifest()["cases"] if kind is None or case["kind"] == kind]


def _fragment(case: dict) -> _Fragment:
    return _Fragment(_read(case["fragment"]["html"]))


def _sequence() -> dict:
    return json.loads(_read(next(c for c in _cases("patch_sequence"))["file"]))


@pytest.fixture(scope="module")
def generator():
    spec = importlib.util.spec_from_file_location("gen_mock_studio_fixtures", REPO / "scripts" / "gen_mock_studio_fixtures.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_manifest_hashes_every_file():
    files = _manifest()["files"]
    on_disk = {p.relative_to(FIXTURES).as_posix() for p in FIXTURES.rglob("*") if p.is_file()} - {"manifest.json"}

    assert set(files) == on_disk
    for name, digest in files.items():
        assert hashlib.sha256((FIXTURES / name).read_bytes()).hexdigest() == digest, name


def test_the_committed_manifest_is_what_the_generator_writes(generator):
    assert (FIXTURES / "manifest.json").read_text(encoding="utf-8") == generator.render_manifest(), \
        "stale manifest: run scripts/gen_mock_studio_fixtures.py"


def test_the_manifest_is_well_formed():
    manifest = _manifest()
    assert manifest["schema"] == 1
    assert set(manifest["packs"]) == {"android-m3e", "ios-26", "macos-26", "web-saas"}
    assert list(manifest["lint_rules"]) == [f"SLOP-{n:02d}" for n in range(1, 11)] + ["REQ-1", "REQ-2", "REQ-3"]
    assert list(manifest["structural_checks"]) == ["S1", "S2", "S3"]
    ids = [case["id"] for case in manifest["cases"]]
    assert len(ids) == len(set(ids))
    results = {"accept", "refuse_lint", "refuse_structural", "patch_sequence"}
    for case in manifest["cases"]:
        assert {"id", "kind", "what", "tool", "expect"} <= set(case), case["id"]
        assert case["expect"]["result"] in results, case["id"]
        if case["kind"] == "patch_sequence":
            assert case["file"] in manifest["files"]
            continue
        assert case["tool"] == "mock_render"
        assert set(case["fragment"]) == {"html", "css"}
        assert set(case["fragment"].values()) <= set(manifest["files"]), case["id"]
        args = case["tool_args"]
        assert {"name", "title", "pack", "targets", "fallback_text"} <= set(args), case["id"]
        if case.get("vector") != "unknown_pack":
            assert args["pack"] in manifest["packs"] and args["targets"] == [args["pack"]], case["id"]
        expect = case["expect"]
        if expect["result"] == "refuse_lint":
            rules = [failure["rule"] for failure in expect["failures"]]
            assert rules and len(rules) == len(set(rules)) and set(rules) <= set(manifest["lint_rules"]), case["id"]
        if expect["result"] == "refuse_structural":
            assert expect["check"] in manifest["structural_checks"], case["id"]


def test_every_fixture_file_belongs_to_a_case():
    manifest = _manifest()
    used = set()
    for case in manifest["cases"]:
        used |= set(case.get("fragment", {}).values()) | ({case["file"]} if "file" in case else set())
    for step in _sequence()["steps"]:
        used |= {step["expect"][key] for key in ("html", "css") if key in step["expect"]}
    assert used == set(manifest["files"])


def test_the_required_cases_are_all_there():
    manifest = _manifest()
    ids = {case["id"] for case in manifest["cases"]}
    assert {"crafted_coordinator_threads", "crafted_astro_sequencer_hud", "generic_slop", "patch_threads_r1_r4"} <= ids
    per_rule = {case["rule"]: case for case in _cases("lint_rule")}
    assert set(per_rule) == set(manifest["lint_rules"]) and len(_cases("lint_rule")) == 13
    for rule, case in per_rule.items():
        assert [f["rule"] for f in case["expect"]["failures"]] == [rule], case["id"]
    assert {case["vector"] for case in _cases("hostile")} == set(manifest["s1_vectors"]) == set(NEEDLES)
    assert all(case["expect"]["check"] == "S1" for case in _cases("hostile"))


def test_the_generic_slop_fails_the_rules_tasks_2_2_lists():
    slop = next(case for case in _cases() if case["id"] == "generic_slop")
    assert [f["rule"] for f in slop["expect"]["failures"]] == [
        "SLOP-01", "SLOP-02", "SLOP-03", "SLOP-04", "SLOP-06", "SLOP-07", "REQ-1", "REQ-2", "REQ-3"]


@pytest.mark.parametrize("case", [c for c in _cases() if c["kind"] not in {"hostile", "structural", "patch_sequence"}],
                         ids=lambda c: c["id"])
def test_fragments_that_reach_the_linter_have_valid_unique_mids(case):
    fragment = _fragment(case)
    mids = fragment.mids()
    assert len(mids) == len(fragment.elements), "every element carries a data-mid"
    assert len(mids) == len(set(mids)) and all(MID.match(mid) for mid in mids)
    assert len(fragment.elements) <= 400 and max(depth for *_, depth in fragment.elements) <= 32
    assert "<script" not in _read(case["fragment"]["html"]).lower()
    for failure in case["expect"].get("failures", []):
        assert set(failure["mids"]) <= set(mids), failure


@pytest.mark.parametrize("case", [c for c in _cases() if c["expect"]["result"] == "accept"], ids=lambda c: c["id"])
def test_passing_fragments_declare_every_state(case):
    states = {attrs.get("data-state") for _, attrs, _ in _fragment(case).elements}
    assert {"populated", "loading", "empty", "error"} <= states


@pytest.mark.parametrize("case", _cases("hostile"), ids=lambda c: c["id"])
def test_each_hostile_fragment_carries_its_vector(case):
    text = _read(case["fragment"]["html"]) + _read(case["fragment"]["css"])
    assert NEEDLES[case["vector"]] in text


def test_the_structural_fragments_break_what_they_claim():
    by_vector = {case["vector"]: case for case in _cases("structural")}
    frag = {vector: _fragment(case) for vector, case in by_vector.items()}
    dup = frag["duplicate_mid"].mids()
    assert dup.count("row_1") == 2
    assert len(frag["missing_mid"].mids()) == len(frag["missing_mid"].elements) - 1
    assert "Calibrate Now" in frag["bad_mid_pattern"].mids()
    assert by_vector["unknown_pack"]["tool_args"]["pack"] not in _manifest()["packs"]
    assert len(frag["too_many_elements"].elements) == by_vector["too_many_elements"]["expect"]["count"] == 900
    assert max(d for *_, d in frag["too_deep"].elements) == by_vector["too_deep"]["expect"]["depth"] == 34
    assert max(map(len, frag["long_text"].texts)) == 2001
    big = by_vector["oversized"]["fragment"]
    assert len((FIXTURES / big["html"]).read_bytes()) + len((FIXTURES / big["css"]).read_bytes()) > 65536
    assert len(frag["oversized"].elements) <= 400 and max(map(len, frag["oversized"].texts)) <= 2000
    assert any(tag == "marquee" for tag, *_ in frag["element_not_allowed"].elements)
    assert any("contenteditable" in attrs for _, attrs, _ in frag["attribute_not_allowed"].elements)
    assert "-webkit-app-region" in _read(by_vector["css_property_not_allowed"]["fragment"]["css"])


def test_the_patch_sequence_runs_r1_to_r4_and_beyond():
    sequence = _sequence()
    case = next(c for c in _cases("patch_sequence"))
    render = next(c for c in _cases() if c["id"] == sequence["render_case"])
    state = {"revision": 1, "html": render["fragment"]["html"]}
    accepted = []
    for step in sequence["steps"]:
        args, expect = step["tool_args"], step["expect"]
        assert args["name"] == sequence["surface_name"] == render["tool_args"]["name"]
        for op in args["ops"]:
            assert OPS[op["op"]] <= set(op), op
            assert op["op"] != "insert_subtree" or ("index" in op) != ("before_mid" in op), op
        known = set(_Fragment(_read(state["html"])).mids())
        if expect["result"] == "accept":
            assert args["base_revision"] == state["revision"], step["id"]
            for op in args["ops"]:
                assert {op.get(key) for key in ("mid", "parent_mid", "before_mid")} - {None} <= known, op
            new = expect.get("new_revision", True)
            assert expect["revision"] == state["revision"] + (1 if new else 0), step["id"]
            state = {"revision": expect["revision"], "html": expect["html"]}
            accepted.append(expect["revision"])
        else:
            assert expect["revision"] == state["revision"] and expect["html"] == state["html"], step["id"]
        if expect["result"] == "refuse_stale":
            assert args["base_revision"] < expect["current_revision"] == state["revision"]
        if expect["result"] == "refuse_unknown_mid":
            assert expect["unknown_mid"] not in known and set(expect["nearest_first_in"]) <= known
    assert accepted[:3] == [2, 3, 4] and state["revision"] == case["expect"]["final_revision"]
    ops_used = {op["op"] for step in sequence["steps"] for op in step["tool_args"]["ops"]}
    assert ops_used == set(OPS)
    first = sequence["steps"][0]
    assert len(json.dumps(first["tool_args"]).encode()) <= 400, "a single-row edit stays patch-sized"


@pytest.mark.skipif(not os.environ.get("HERMES_MOCK_STUDIO_APP_COPY"),
                    reason="set HERMES_MOCK_STUDIO_APP_COPY to the app's test/fixtures/mock_studio to compare")
def test_the_app_copy_is_byte_identical(generator):
    assert generator.compare(Path(os.environ["HERMES_MOCK_STUDIO_APP_COPY"])) == []
