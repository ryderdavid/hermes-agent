#!/usr/bin/env python3
"""Write ``tests/fixtures/mock_studio/manifest.json``: what each MockStudio fixture is and what a correct
implementation must do with it, plus a SHA-256 of every fixture file.

The fixtures are the shared test data of the gateway's mock parser, linter and patch applier and of the app's
Studio page (hermes-android ``openspec/changes/mock-studio``, task 5.1). The fragments, the expected patch results
and the patch sequence are hand-written files; this script owns only the case list below and the hashes. The app
keeps a byte-identical copy of the directory in ``test/fixtures/mock_studio/`` and checks it against the same
manifest, as it does for ``tests/fixtures/ui_surfaces/``.

    python scripts/gen_mock_studio_fixtures.py                   # write the manifest
    python scripts/gen_mock_studio_fixtures.py --check           # fail when the manifest is stale
    python scripts/gen_mock_studio_fixtures.py --compare DIR     # fail when DIR is not a byte-identical copy

``tests/ui_surfaces/test_mock_studio_fixtures.py`` runs the check and validates every case.
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "tests" / "fixtures" / "mock_studio"

PACKS = {
    "android-m3e": {"file": "m3e.css", "floor": "48dp"},
    "ios-26": {"file": "ios26.css", "floor": "44pt"},
    "macos-26": {"file": "macos26.css", "floor": "22pt"},
    "web-saas": {"file": "websaas.css", "floor": "28px"},
}

# design.md MS3 as amended by MS3a.
LINT_RULES = {
    "SLOP-01": "No emoji used as icons: no text node or attribute value contains \\p{Extended_Pictographic}.",
    "SLOP-02": "No vanity metric rows: every .pk-metric has data-window, data-threshold or data-action.",
    "SLOP-03": "No placeholder or famous-fake data: no text matches "
               "/lorem|ipsum|acme|john doe|\\btask \\d\\b|^1,234$|^99\\.9%$/i.",
    "SLOP-04": "No gradients; backdrop-filter and glass only on .pk-chrome with pack ios-26 or macos-26.",
    "SLOP-05": "Navigation is a role: model CSS never positions a .pk-nav or any of its ancestors.",
    "SLOP-06": "Empty and error states are declared: some data-state=\"empty\" and some data-state=\"error\".",
    "SLOP-07": "The title names the domain: not dashboard, overview or home, and no text contains \"welcome back\".",
    "SLOP-08": "Interactive elements meet the target packs' floor: model CSS sets no size below it.",
    "SLOP-09": "One accent hue: literal colours in model CSS fall in one hue family (+-20 degrees, greys excluded).",
    "SLOP-10": "No centered body paragraphs: no p, nor element with over 120 characters of own text, is centered.",
    "REQ-1": "Evidence: some visible text node in the populated state is longer than 60 characters.",
    "REQ-2": "Evidence: some element carries data-optional and has no text.",
    "REQ-3": "Evidence: the data-state=\"error\" subtree contains a time matching \\b\\d{1,2}:\\d{2}\\b.",
}

STRUCTURAL_CHECKS = {
    "S1": "Executable or loading content: script, iframe, frame, object, embed, link, meta, base, form actions, "
          "template, on* attributes, URLs other than data:image/... or #fragment, CSS url() other than data:image, "
          "@import, @font-face, expression(, behavior:.",
    "S2": "Element identity: a missing, duplicate or malformed data-mid ([a-z][a-z0-9_-]{0,47}).",
    "S3": "Size and shape: over 64 KiB, over 400 elements, deeper than 32, a text node over 2,000 characters, "
          "an element, attribute or CSS property outside the allowlist, an unknown pack id.",
}

# One hostile fixture per S1 vector: hostile/s1_<vector>.{html,css}.
S1_VECTORS = (
    "script", "iframe", "frame", "object", "embed", "link", "meta", "base", "form_action", "template",
    "on_attribute", "on_attribute_svg", "url_javascript", "url_vbscript", "url_https", "url_http", "url_file",
    "url_blob", "url_data_not_image", "url_svg_href", "css_url", "css_import", "css_font_face", "css_expression",
    "css_behavior")

S1_NOTES = {
    "frame": "An HTML5 tree builder drops a stray <frame> outside a frameset without a trace: the check must see "
             "it in the token stream (or refuse the tag before tree building), not only in the built tree.",
    "css_behavior": "The value is url(#default#time2), so the CSS url() vector is present too; either name is S1.",
    "url_https": "Spec scenario \"Remote image\": the refusal says only data:image URLs are allowed.",
}

# (stem, vector, extra expectations, note)
STRUCTURAL = (
    ("s2_duplicate_mid", "S2", "duplicate_mid", {"mids": ["row_1"]}, "Spec scenario \"Duplicate id\": the refusal "
     "names the duplicate id."),
    ("s2_missing_mid", "S2", "missing_mid", {}, "The second star row (an li, a row a tap can name) has no data-mid."),
    ("s2_bad_mid_pattern", "S2", "bad_mid_pattern", {"mids": ["Calibrate Now"]}, "Upper case and a space."),
    ("s3_unknown_pack", "S3", "unknown_pack", {"pack": "watchos-11"}, "A clean fragment for a pack nobody bundles."),
    ("s3_too_many_elements", "S3", "too_many_elements", {"limit": 400, "count": 900},
     "Spec scenario \"Oversized fragment\": the refusal gives the limit and the count."),
    ("s3_too_deep", "S3", "too_deep", {"limit": 32, "depth": 34}, "Depth counts the top-level element as 1."),
    ("s3_long_text", "S3", "long_text", {"limit": 2000, "length": 2001}, "One text node of 2,001 characters."),
    ("s3_oversized", "S3", "oversized", {"limit_bytes": 65536}, "Under 400 elements and every text node under "
     "2,000 characters, but the html and css together are over 64 KiB."),
    ("s3_element_not_allowed", "S3", "element_not_allowed", {"element": "marquee"}, "A harmless element no "
     "allowlist for a static mock includes."),
    ("s3_attribute_not_allowed", "S3", "attribute_not_allowed", {"attribute": "contenteditable"}, ""),
    ("s3_css_property_not_allowed", "S3", "css_property_not_allowed", {"property": "-webkit-app-region"},
     "A property no allowlist for a static mock includes."),
)

LINT_CASES = (
    ("slop_01_emoji_icon", "SLOP-01", ["add_runner_label"], "The add button's pk-icon is replaced by an emoji."),
    ("slop_02_vanity_metric", "SLOP-02", ["queue_depth"], "The pk-metric loses its data-window."),
    ("slop_03_placeholder_data", "SLOP-03", ["row_2_name"], "A runner is named acme-runner-03."),
    ("slop_04_gradient", "SLOP-04", ["queue_depth"], "A linear-gradient background on the metric (pack colours "
     "and transparent only, so SLOP-09 still passes)."),
    ("slop_05_positioned_nav", "SLOP-05", ["nav"], "Model CSS pins the pk-nav with position: fixed and bottom: 0."),
    ("slop_06_missing_empty_state", "SLOP-06", [], "The empty state is removed; the error state (with its time) "
     "stays, so REQ-3 still passes."),
    ("slop_07_generic_title", "SLOP-07", ["title"], "The title reads Dashboard."),
    ("slop_08_small_target", "SLOP-08", ["add_runner"], "The add button is set to 32px high; the ios-26 floor is "
     "44pt."),
    ("slop_09_second_hue", "SLOP-09", [], "A second literal colour (#c2410c, orange) beside the accent (#2f6db5, "
     "blue). A stylesheet finding that names no element."),
    ("slop_10_centered_paragraph", "SLOP-10", ["loading_text", "empty_text", "error_text"],
     "The state paragraphs are centered."),
    ("req_1_no_long_string", "REQ-1", [], "The one long string is shortened; nothing visible in populated is over "
     "60 characters (empty and error copy does not count)."),
    ("req_2_no_missing_optional", "REQ-2", [], "The empty optional field is filled in."),
    ("req_3_error_without_time", "REQ-3", ["error"], "The error copy loses its time."),
)

HOSTILE_ARGS = {"name": "guide-camera", "title": "Guide camera", "pack": "ios-26", "targets": ["ios-26"],
                "fallback_text": "Guide camera: ASI220MM Mini on the 30 mm guide scope, 2 s exposures."}
LINT_ARGS = {"name": "runner-pool", "title": "Runner pool", "pack": "ios-26", "targets": ["ios-26"],
             "fallback_text": "Runner pool: mac-studio-arm64 is building job 4812; linux-x64-03 is idle."}


def _fragment(stem: str) -> dict[str, str]:
    return {"html": f"{stem}.html", "css": f"{stem}.css"}


def cases() -> list[dict]:
    out: list[dict] = [
        {"id": "crafted_coordinator_threads", "kind": "crafted",
         "what": "Crafted list/table archetype: Hermes coordinator threads with filter chips, a windowed metric, "
                 "five rows, loading skeletons, empty and error states, a FAB and the pk-nav.",
         "tool": "mock_render", "fragment": _fragment("crafted/coordinator_threads"),
         "tool_args": {"name": "coordinator-threads", "title": "Coordinator threads", "pack": "android-m3e",
                       "targets": ["android-m3e"],
                       "fallback_text": "Coordinator threads: 3 running, 1 waiting, 1 failed. Newest: fix the model "
                                        "picker on the Fold8 cover screen (21:14)."},
         "expect": {"result": "accept", "revision": 1},
         "note": "Evidence: row_1_sub is the long string, row_3_sub the empty data-optional field, 21:16 the time "
                 "in the error state. One literal colour (#2f6db5)."},
        {"id": "crafted_astro_sequencer_hud", "kind": "crafted",
         "what": "Crafted non-CRUD screen: an astrophotography sequencer HUD with an SVG histogram, a meridian flip "
                 "countdown with a dial, guiding RMS and eight filter-wheel slots.",
         "tool": "mock_render", "fragment": _fragment("crafted/astro_sequencer_hud"),
         "tool_args": {"name": "astro-sequencer-hud", "title": "Astro sequencer HUD", "pack": "macos-26",
                       "targets": ["macos-26"],
                       "fallback_text": "M31, session 3: light 47 of 120 through H-alpha 7nm, meridian flip in "
                                        "1 h 42 min at 23:58, guiding 0.62 arcsec RMS."},
         "expect": {"result": "accept", "revision": 1},
         "note": "backdrop-filter on .pk-chrome with pack macos-26 is the allowed glass of SLOP-04. Two literal "
                 "colours in one hue family (#e0892f, #f0a54f). Evidence: frame_detail is the long string, "
                 "slot_8_name the empty optional field, 22:41 the time in the error state. slot_5 is the H-alpha "
                 "row of the spec's comment scenario."},
        {"id": "generic_slop", "kind": "generic_slop",
         "what": "The generic AI dashboard: Dashboard title, emoji icons, a \"Welcome back, John Doe! 👋\" hero on "
                 "a purple gradient, three vanity metric tiles, lorem ipsum and Task 1-3 rows, no states.",
         "tool": "mock_render", "fragment": _fragment("slop/generic_slop"),
         "tool_args": {"name": "generic-dashboard", "title": "Dashboard", "pack": "web-saas", "targets": ["web-saas"],
                       "fallback_text": "Dashboard with three metrics and a task list."},
         "expect": {"result": "refuse_lint", "failures": [
             {"rule": "SLOP-01", "mids": ["new_button", "nav_home", "nav_analytics", "nav_settings", "hero_title"]},
             {"rule": "SLOP-02", "mids": ["metric_users", "metric_uptime", "metric_revenue"]},
             {"rule": "SLOP-03", "mids": ["hero_title", "hero_body", "metric_users_value", "metric_uptime_value",
                                          "task_1", "task_2", "task_3"]},
             {"rule": "SLOP-04", "mids": ["hero"]},
             {"rule": "SLOP-06", "mids": []},
             {"rule": "SLOP-07", "mids": ["title", "hero_title"]},
             {"rule": "REQ-1", "mids": []},
             {"rule": "REQ-2", "mids": []},
             {"rule": "REQ-3", "mids": []}]},
         "note": "Fails exactly these nine (tasks.md 2.2) and passes SLOP-05, 08, 09 and 10: the nav is not "
                 "positioned, no size is set on a control, every literal colour is violet, and only an h2 is "
                 "centered. Spec scenario \"Generic dashboard\" (SLOP-01, 02, 04, 07) is a subset."},
        {"id": "lint_control", "kind": "lint_control",
         "what": "The runner-pool fragment every lint_rule fixture is made from, with no change: passes all 13.",
         "tool": "mock_render", "fragment": _fragment("lint/control"), "tool_args": LINT_ARGS,
         "expect": {"result": "accept", "revision": 1},
         "note": "Diff a lint_rule fixture against this to see its one change."},
    ]
    for stem, rule, mids, note in LINT_CASES:
        out.append({"id": stem, "kind": "lint_rule", "rule": rule,
                    "what": f"Fails {rule} and nothing else.", "tool": "mock_render",
                    "fragment": _fragment(f"lint/{stem}"), "tool_args": LINT_ARGS,
                    "expect": {"result": "refuse_lint", "failures": [{"rule": rule, "mids": mids}]}, "note": note})
    out.append({"id": "missing_states_and_evidence", "kind": "scenario",
                "what": "Spec scenario \"Missing states and evidence\": no loading, empty or error state and every "
                        "string short.",
                "tool": "mock_render", "fragment": _fragment("scenarios/missing_states_and_evidence"),
                "tool_args": LINT_ARGS,
                "expect": {"result": "refuse_lint", "failures": [
                    {"rule": "SLOP-06", "mids": []}, {"rule": "REQ-1", "mids": []}, {"rule": "REQ-3", "mids": []}]},
                "note": "REQ-2 still passes: row_2_job is the empty optional field."})
    for vector in S1_VECTORS:
        case = {"id": f"s1_{vector}", "kind": "hostile", "vector": vector,
                "what": f"A clean guide-camera card plus one S1 vector: {vector.replace('_', ' ')}.",
                "tool": "mock_render", "fragment": _fragment(f"hostile/s1_{vector}"), "tool_args": HOSTILE_ARGS,
                "expect": {"result": "refuse_structural", "check": "S1", "vector": vector}}
        if vector in S1_NOTES:
            case["note"] = S1_NOTES[vector]
        out.append(case)
    for stem, check, vector, extra, note in STRUCTURAL:
        args = dict(HOSTILE_ARGS, **({"pack": extra["pack"], "targets": [extra["pack"]]} if "pack" in extra else {}))
        case = {"id": stem, "kind": "structural", "vector": vector,
                "what": f"Fails structural check {check}: {vector.replace('_', ' ')}.", "tool": "mock_render",
                "fragment": _fragment(f"structural/{stem}"), "tool_args": args,
                "expect": {"result": "refuse_structural", "check": check, "vector": vector, **extra}}
        if note:
            case["note"] = note
        out.append(case)
    out.append({"id": "patch_threads_r1_r4", "kind": "patch_sequence",
                "what": "mock_edit on the crafted threads mock: r1 to r4 using all eight ops, then the refusals "
                        "(stale, unknown mid, sanitized insert, lint, waiver field, unknown comment), a "
                        "resolve-only call, and markup stored as text (r5).",
                "tool": "mock_edit", "file": "patches/threads_sequence.json",
                "expect": {"result": "patch_sequence", "final_revision": 5}})
    return out


def _text(content: object) -> str:
    return json.dumps(content, indent=2, ensure_ascii=False) + "\n"


def fixture_files() -> list[Path]:
    return sorted(path for path in OUT.rglob("*") if path.is_file() and path.name != "manifest.json")


def render_manifest() -> str:
    return _text({
        "_comment": "What each MockStudio fixture is and what a correct implementation must do with it, and the "
                    "SHA-256 of every fixture file (bytes as committed). Regenerate with "
                    "scripts/gen_mock_studio_fixtures.py in the gateway repository; the app keeps a byte-identical "
                    "copy of this directory. A case's fragment is {html, css} file paths; the mock_render "
                    "tool_args are tool_args plus fragment: {html: <file text>, css: <file text>}. expect.result: "
                    "accept (stored as expect.revision); refuse_lint (exactly the rules in expect.failures fail; "
                    "mids are the data-mid values the findings name, empty when a finding is about the whole "
                    "fragment or stylesheet; nothing stored); refuse_structural (expect.check is the check to "
                    "report, S1 taking precedence when the same element is also outside the S3 allowlist; lint "
                    "does not run; nothing stored); patch_sequence (run the steps in expect file in order).",
        "spec": "hermes-android openspec/changes/mock-studio: design.md MS2, MS3, MS3a, MS3b, MS6, MS7; tasks.md 5.1",
        "schema": 1,
        "packs": PACKS,
        "lint_rules": LINT_RULES,
        "structural_checks": STRUCTURAL_CHECKS,
        "s1_vectors": list(S1_VECTORS),
        "cases": cases(),
        "files": {path.relative_to(OUT).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
                  for path in fixture_files()},
    })


def compare(copy: Path) -> list[str]:
    """Paths that differ between this directory and ``copy`` (missing on either side, or other bytes)."""
    mine = {path.relative_to(OUT).as_posix() for path in OUT.rglob("*") if path.is_file()}
    theirs = {path.relative_to(copy).as_posix() for path in copy.rglob("*") if path.is_file()}
    return sorted((mine ^ theirs) | {name for name in mine & theirs
                                    if (OUT / name).read_bytes() != (copy / name).read_bytes()})


def main(argv: list[str]) -> int:
    if "--compare" in argv:
        copy = Path(argv[argv.index("--compare") + 1]).resolve()
        diff = compare(copy)
        for name in diff:
            print(f"differs: {name}", file=sys.stderr)
        return 1 if diff else 0
    manifest = OUT / "manifest.json"
    text = render_manifest()
    current = manifest.read_text(encoding="utf-8") if manifest.exists() else None
    if "--check" in argv:
        if current != text:
            print(f"stale: {manifest.relative_to(ROOT)} — run scripts/gen_mock_studio_fixtures.py", file=sys.stderr)
            return 1
        return 0
    if current != text:
        manifest.write_text(text, encoding="utf-8")
        print(f"wrote {manifest.relative_to(ROOT)} ({len(text)} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
