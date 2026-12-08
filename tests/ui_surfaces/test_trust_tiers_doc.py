"""docs/ui-surfaces.md section 13 lists every renderer this gateway serves with exactly one trust tier
(openspec ``surface-guardrails-and-baseline`` GB-D1, task 2.1). The renderers are found in the code, not
in the doc: every ``RENDERER = "..."`` constant under ``ui_surfaces/``."""

import re
from pathlib import Path

from ui_surfaces import a2ui, canvas, vega_lite

ROOT = Path(__file__).resolve().parents[2]
DOC = (ROOT / "docs" / "ui-surfaces.md").read_text(encoding="utf-8-sig")
TIERS = ("T0", "T1", "T2", "T3")


def _section() -> str:
    start = DOC.index("\n## 13. Trust tiers\n")
    return DOC[start:DOC.index("\n## ", start + 1)]


def _table(header: str) -> list[list[str]]:
    lines = _section().split("\n")
    start = next(i for i, line in enumerate(lines) if line.startswith(header))
    rows = []
    for line in lines[start + 2:]:
        if not line.startswith("|"):
            break
        rows.append([cell.strip() for cell in line.strip("|").split("|")])
    return rows


def _code_renderers() -> set[str]:
    found = set()
    for path in (ROOT / "ui_surfaces").glob("*.py"):
        found.update(re.findall(r'^RENDERER = "([a-z0-9_]+)"$', path.read_text(encoding="utf-8"), re.MULTILINE))
    return found


def _tiers(cell: str) -> list[str]:
    return re.findall(r"\bT[0-9]\b", cell)


def test_every_renderer_in_code_is_listed_once_with_one_tier():
    served = _code_renderers()
    assert {a2ui.RENDERER, canvas.RENDERER} <= served  # the scan finds the known ones
    rows = _table("| Renderer |")
    names = [re.match(r"`([^`]+)`", row[0]).group(1) for row in rows]
    for renderer in served:
        assert names.count(renderer) == 1, renderer
    for row in rows:
        tiers = _tiers(row[2])
        assert len(tiers) == 1 and tiers[0] in TIERS, row[0]


def test_the_current_renderers_have_their_design_tiers():
    rows = {re.match(r"`([^`]+)`", row[0]).group(1): _tiers(row[2])[0] for row in _table("| Renderer |")}
    assert rows[a2ui.RENDERER] == "T0"
    assert rows[canvas.RENDERER] == "T1"
    assert rows[vega_lite.RENDERER] == "T1"  # a Vega-Lite view in the trusted page (hermes-catalog-v1-1 C3-D9)
    assert rows["MEDIA:"] == "T2"  # HTML sent as a MEDIA: line, including Open Design revisions
    assert set(rows) == _code_renderers() | {"MEDIA:"}  # no row for a renderer the gateway does not serve


def test_the_tier_and_placement_tables_cover_each_tier_once():
    tiers = [_tiers(row[0]) for row in _table("| Tier | Data from |")]
    assert [t[0] for t in tiers] == list(TIERS)
    placement = [_tiers(row[0]) for row in _table("| Tier | Phone")]
    assert [t[0] for t in placement] == list(TIERS)
    assert "bridge never points at code the model or a third party" in " ".join(_section().split())
