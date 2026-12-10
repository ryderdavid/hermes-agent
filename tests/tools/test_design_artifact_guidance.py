"""Reply-form, referent and non-head guidance fixtures, plus parity with the app's artifact contract.

openspec contextual-visual-replies tasks 3.1, 3.2, 3.4 (gateway half). The fixtures pin the rule each
acceptance case depends on to the prompt text the model receives; they do not run a model.
The contract half re-implements the app's parser (hermes-android v2.1.31-you.60,
``lib/core/artifacts/design_artifact.dart``) and checks that what the helper writes parses there.
"""

from __future__ import annotations

import re

import pytest

from ui_surfaces.guidance import (
    DESIGN_ARTIFACT_GUIDANCE, DESIGN_ARTIFACT_UNAVAILABLE, REPLY_FORM_GUIDANCE, SURFACES_GUIDANCE, prompt_section,
)

OD = ["mcp__open_design__write_file", "mcp__open_design__create_artifact"]
FULL = prompt_section(["ui_render", "ui_ask", "design_artifact_export", *OD])

# (case, phrases that must be in the prompt for the expected behaviour)
FIXTURES = [
    # 3.1 reply form
    ("slip status -> text", ["Plain text by default", "status"]),
    ("simple fact -> no surface", ["a single date or number"]),
    ("hypothetical timeline -> surface from catalog", ["sequence", "shifted timeline as a Table or Diagram",
                                                       "text that states its point"]),
    ("briefing on request only", ["only when the user asks for one; never unprompted"]),
    # 3.2 referent
    ("context is a reference, not a request", ['"[viewing artifact]"', "It is a reference, not a request",
                                              "Decide from the words alone"]),
    ("displayed head + change -> revision", ["a change request targets it",
                                             "For a change request, the target is the displayed revision"]),
    ("reference is never mutation authority", ["Only the user's words authorize a change",
                                               "block never does", "only for a message that asks for a change"]),
    ("restore only after the user chose the base", ["Starting from rN, once the user chose it"]),
    ("restore refused -> offer the latest", ["If restore is refused, say so and offer to apply the change"]),
    ("thanks -> no revision", ["thanks or an unrelated message gets an ordinary reply"]),
    ("question -> answer, no revision", ["a question about it is answered from it"]),
    ("unrelated -> no mention", ["does not mention it"]),
    ("single artifact none displayed -> revise it", ["With none displayed, the only document in the chat"]),
    ("two artifacts none displayed -> ask", ["with several, ask which and create nothing"]),
    ("surface referent never revises a document", ['A "[viewing surface]" block never targets a document']),
    ("revise only what was asked", ["Revise only what was asked; keep the rest"]),
    # 3.3 failure reporting
    ("rejection -> text, no announcement", ["nothing was published: explain in text and announce no revision"]),
    ("deliver as MEDIA line", ["returned media line, alone on its line"]),
    # 3.4 non-head
    ("viewing r1 with r2 -> ask, create nothing", ["head: no, create nothing yet", "say which revision is the "
                                                   "latest and ask"]),
    ("explicit base skips the question", ['"apply it to the latest"', '"go back to r1"']),
    ("start from rN -> restore, parent_n, say excluded", ["action=restore", "parent_n=N",
                                                          "later changes are not included"]),
    ("authoring route is explicit", ["Write the document yourself", "start_run) is unavailable here"]),
    ("standalone authoring", ["self-contained HTML entry file", "no CDN"]),
]


@pytest.mark.parametrize("case,phrases", FIXTURES, ids=[c for c, _ in FIXTURES])
def test_guidance_fixture(case, phrases):
    for phrase in phrases:
        assert phrase in FULL, (case, phrase)


def test_sections_are_gated_by_the_tools_the_session_has():
    assert REPLY_FORM_GUIDANCE in prompt_section(["ui_render"])
    assert "Durable documents" not in prompt_section(["ui_render"])
    # no surface client -> no artifact tool -> no word about either (spec: surfaces off -> text)
    assert prompt_section(["terminal", *OD]) == ""
    # tool present but Open Design not connected -> say so in text
    assert DESIGN_ARTIFACT_UNAVAILABLE in prompt_section(["ui_render", "design_artifact_export"])
    assert DESIGN_ARTIFACT_GUIDANCE in FULL and FULL.count("## Durable documents") == 1
    assert FULL.index(SURFACES_GUIDANCE) < FULL.index(REPLY_FORM_GUIDANCE) < FULL.index(DESIGN_ARTIFACT_GUIDANCE)


def test_no_rule_makes_the_displayed_revision_a_target_without_a_change_request():
    """Every sentence that names the displayed revision as a target is conditioned on a change request."""
    from tools.design_artifact_export import DESIGN_ARTIFACT_EXPORT_SCHEMA
    texts = [FULL, DESIGN_ARTIFACT_EXPORT_SCHEMA["description"],
             *(p["description"] for p in DESIGN_ARTIFACT_EXPORT_SCHEMA["parameters"]["properties"].values())]
    for text in texts:
        for sentence in re.split(r"(?<=[.;:])\s+|\n", text):
            low = sentence.lower()
            if "displayed revision" in low and ("target" in low or "based on" in low or "made from" in low):
                assert "change request" in low or "a change" in low or "it is a reference" in low, sentence
    assert "never permission" in DESIGN_ARTIFACT_EXPORT_SCHEMA["description"]
    base_n = DESIGN_ARTIFACT_EXPORT_SCHEMA["parameters"]["properties"]["base_n"]["description"]
    assert "displayed" not in base_n and "user chose" in base_n


def test_sections_stay_short():
    assert len(REPLY_FORM_GUIDANCE.encode()) < 1200 and len(DESIGN_ARTIFACT_GUIDANCE.encode()) < 2000


# --- parity with the app's parser (v2.1.31-you.60 design_artifact.dart) --------------------------------

_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_FILE = re.compile(r"^([a-z0-9-]{1,48})\.r([1-9][0-9]{0,8})\.html$")
_META_TAG = re.compile(r"""<meta\b[^>]*\bname\s*=\s*["']?hermes-artifact["']?[^>]*>""", re.IGNORECASE)
_CONTENT = re.compile(r"""\bcontent\s*=\s*(?:"([^"]*)"|'([^']*)')""", re.IGNORECASE)
_SEP = re.compile(r";(?=\s*(?:project|artifact|revision|n|title|parent)=)")


def app_ref_from_path(path: str):
    segs = path.replace("\\", "/").split("/")
    if len(segs) < 5 or any(s in ("..", ".") for s in segs) or segs[-4] != "design" or segs[-5] != "artifacts":
        return None
    m = _FILE.match(segs[-1])
    if not (m and _ID.match(segs[-3]) and _ID.match(segs[-2])):
        return None
    return segs[-3], segs[-2], int(m.group(2))


def app_meta(data: bytes):
    text = data[:65536].decode("utf-8", "replace")
    tags = _META_TAG.findall(text)
    assert len(tags) == 1
    match = _CONTENT.search(tags[0])
    assert match is not None
    content = match.group(1) or match.group(2)
    assert 0 < len(content) <= 512 and "<" not in content and ">" not in content
    fields = dict(part.split("=", 1) for part in _SEP.split(content))
    assert all(_ID.match(fields[k]) for k in ("project", "artifact", "revision"))
    assert len(fields.get("title", "")) <= 120
    if "parent" in fields:
        assert int(fields["parent"]) < int(fields["n"])
    return fields


def test_helper_output_parses_in_the_app(tmp_path):
    from tests.tools.test_design_artifact_export import FakeOD, page
    from tools import design_artifact_export as tool

    od = FakeOD()
    root = tmp_path / "artifacts" / "design"
    common = {"project_id": "hermes-gen60-demo", "artifact_id": "slip-brief"}
    r1 = tool.export_revision({**common, "slug": "q3-brief", "title": "Q3 & \"risk\"; summary",
                               "revision_id": od.current},
                              client=od, owner="c", root=root)
    od.write(page("two"))
    tool.export_revision({**common, "base_n": 1, "revision_id": od.current}, client=od, owner="c", root=root)
    tool.restore_base({**common, "base_n": 1}, client=od, owner="c", root=root)
    od.write(page("three"))
    r3 = tool.export_revision({**common, "base_n": 1, "parent_n": 1, "revision_id": od.current}, client=od, owner="c",
                              root=root)
    for out, n in ((r1, 1), (r3, 3)):
        assert app_ref_from_path(out["path"]) == ("hermes-gen60-demo", "slip-brief", n)
        fields = app_meta(open(out["path"], "rb").read())
        assert (fields["project"], fields["artifact"], fields["n"]) == ("hermes-gen60-demo", "slip-brief", str(n))
    assert app_meta(open(r3["path"], "rb").read())["parent"] == "1"
    assert app_meta(open(r1["path"], "rb").read())["title"] == "Q3 &amp; &quot;risk&quot;; summary"
