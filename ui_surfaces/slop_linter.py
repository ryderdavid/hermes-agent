"""The 13 MockStudio lint rules (openspec mock-studio design MS3, owner decisions MS3a).

SLOP-01..10 and REQ-1..3 from Report 3, as plain predicates over a mock's node tree and rule list
(``ui_surfaces/mock.py``). :func:`lint` returns every failing rule at once, each with its id, its text and
the ``data-mid`` values of the elements it is about (none when it is about the whole fragment or
stylesheet), in rule order. A rule the owner waived for this mock (MS3b) is skipped; the structural checks
S1-S3 are not lint rules and are never waived.
"""

from __future__ import annotations

import itertools
import re
from dataclasses import dataclass, field
from typing import Iterable

from .mock import PACK_FLOORS, is_element, text_of
from .mock_colors import hue_of
from .mock_select import Document

RULES = {
    "SLOP-01": "No emoji used as icons: use <i class=\"pk-icon\" data-icon=\"name\">; the pack owns the icon set.",
    "SLOP-02": "No vanity metrics: every .pk-metric needs data-window, data-threshold or data-action.",
    "SLOP-03": "No placeholder or famous-fake data (lorem ipsum, Acme, John Doe, Task 1, 1,234, 99.9%).",
    "SLOP-04": "No gradients; backdrop-filter and glass only on .pk-chrome, and only with pack ios-26 or macos-26.",
    "SLOP-05": "Navigation is a role: never position a .pk-nav or any of its ancestors; the pack places it.",
    "SLOP-06": "Declare an empty state and an error state (data-state=\"empty\" and data-state=\"error\").",
    "SLOP-07": "The title names the domain: not Dashboard, Overview or Home, and no \"Welcome back\".",
    "SLOP-08": "Interactive elements meet the target packs' touch floor: set no size below it.",
    "SLOP-09": "One accent hue: literal colours stay within one hue family; status colours come from --pk-status-*.",
    "SLOP-10": "No centered body paragraphs: no p, nor element with over 120 characters of its own text, is centered.",
    "REQ-1": "Evidence: at least one visible string in the populated state over 60 characters, to test truncation.",
    "REQ-2": "Evidence: at least one missing optional field (an element with data-optional and no text).",
    "REQ-3": "Evidence: the error state shows a time (for example 21:16).",
}
LINT_RULE_IDS = tuple(RULES)

# Unicode Extended_Pictographic (emoji-data.txt, as the ``regex`` module's Unicode tables give it), as ranges.
_PICTOGRAPHIC = (
    (0x00A9, 0x00A9), (0x00AE, 0x00AE), (0x203C, 0x203C), (0x2049, 0x2049), (0x2122, 0x2122), (0x2139, 0x2139),
    (0x2194, 0x2199), (0x21A9, 0x21AA), (0x231A, 0x231B), (0x2328, 0x2328), (0x23CF, 0x23CF), (0x23E9, 0x23F3),
    (0x23F8, 0x23FA), (0x24C2, 0x24C2), (0x25AA, 0x25AB), (0x25B6, 0x25B6), (0x25C0, 0x25C0), (0x25FB, 0x25FE),
    (0x2600, 0x2604), (0x260E, 0x260E), (0x2611, 0x2611), (0x2614, 0x2615), (0x2618, 0x2618), (0x261D, 0x261D),
    (0x2620, 0x2620), (0x2622, 0x2623), (0x2626, 0x2626), (0x262A, 0x262A), (0x262E, 0x262F), (0x2638, 0x263A),
    (0x2640, 0x2640), (0x2642, 0x2642), (0x2648, 0x2653), (0x265F, 0x2660), (0x2663, 0x2663), (0x2665, 0x2666),
    (0x2668, 0x2668), (0x267B, 0x267B), (0x267E, 0x267F), (0x2692, 0x2697), (0x2699, 0x2699), (0x269B, 0x269C),
    (0x26A0, 0x26A1), (0x26A7, 0x26A7), (0x26AA, 0x26AB), (0x26B0, 0x26B1), (0x26BD, 0x26BE), (0x26C4, 0x26C5),
    (0x26C8, 0x26C8), (0x26CE, 0x26CF), (0x26D1, 0x26D1), (0x26D3, 0x26D4), (0x26E9, 0x26EA), (0x26F0, 0x26F5),
    (0x26F7, 0x26FA), (0x26FD, 0x26FD), (0x2702, 0x2702), (0x2705, 0x2705), (0x2708, 0x270D), (0x270F, 0x270F),
    (0x2712, 0x2712), (0x2714, 0x2714), (0x2716, 0x2716), (0x271D, 0x271D), (0x2721, 0x2721), (0x2728, 0x2728),
    (0x2733, 0x2734), (0x2744, 0x2744), (0x2747, 0x2747), (0x274C, 0x274C), (0x274E, 0x274E), (0x2753, 0x2755),
    (0x2757, 0x2757), (0x2763, 0x2764), (0x2795, 0x2797), (0x27A1, 0x27A1), (0x27B0, 0x27B0), (0x27BF, 0x27BF),
    (0x2934, 0x2935), (0x2B05, 0x2B07), (0x2B1B, 0x2B1C), (0x2B50, 0x2B50), (0x2B55, 0x2B55), (0x3030, 0x3030),
    (0x303D, 0x303D), (0x3297, 0x3297), (0x3299, 0x3299), (0x1F004, 0x1F004), (0x1F02C, 0x1F02F), (0x1F094,
    0x1F09F), (0x1F0AF, 0x1F0B0), (0x1F0C0, 0x1F0C0), (0x1F0CF, 0x1F0D0), (0x1F0F6, 0x1F0FF), (0x1F170,
    0x1F171), (0x1F17E, 0x1F17F), (0x1F18E, 0x1F18E), (0x1F191, 0x1F19A), (0x1F1AF, 0x1F1E5), (0x1F201,
    0x1F20F), (0x1F21A, 0x1F21A), (0x1F22F, 0x1F22F), (0x1F232, 0x1F23A), (0x1F23C, 0x1F23F), (0x1F249,
    0x1F25F), (0x1F266, 0x1F321), (0x1F324, 0x1F393), (0x1F396, 0x1F397), (0x1F399, 0x1F39B), (0x1F39E,
    0x1F3F0), (0x1F3F3, 0x1F3F5), (0x1F3F7, 0x1F3FA), (0x1F400, 0x1F4FD), (0x1F4FF, 0x1F53D), (0x1F549,
    0x1F54E), (0x1F550, 0x1F567), (0x1F56F, 0x1F570), (0x1F573, 0x1F57A), (0x1F587, 0x1F587), (0x1F58A,
    0x1F58D), (0x1F590, 0x1F590), (0x1F595, 0x1F596), (0x1F5A4, 0x1F5A5), (0x1F5A8, 0x1F5A8), (0x1F5B1,
    0x1F5B2), (0x1F5BC, 0x1F5BC), (0x1F5C2, 0x1F5C4), (0x1F5D1, 0x1F5D3), (0x1F5DC, 0x1F5DE), (0x1F5E1,
    0x1F5E1), (0x1F5E3, 0x1F5E3), (0x1F5E8, 0x1F5E8), (0x1F5EF, 0x1F5EF), (0x1F5F3, 0x1F5F3), (0x1F5FA,
    0x1F64F), (0x1F680, 0x1F6C5), (0x1F6CB, 0x1F6D2), (0x1F6D5, 0x1F6E5), (0x1F6E9, 0x1F6E9), (0x1F6EB,
    0x1F6F0), (0x1F6F3, 0x1F6FF), (0x1F7DC, 0x1F7F0), (0x1F80C, 0x1F80F), (0x1F848, 0x1F84F), (0x1F85A,
    0x1F85F), (0x1F888, 0x1F88F), (0x1F8AE, 0x1F8AF), (0x1F8BC, 0x1F8BF), (0x1F8C2, 0x1F8CF), (0x1F8D9,
    0x1F8FF), (0x1F90C, 0x1F93A), (0x1F93C, 0x1F945), (0x1F947, 0x1F9FF), (0x1FA58, 0x1FA5F), (0x1FA6E,
    0x1FAFF), (0x1FC00, 0x1FFFD))
_PICTOGRAPHIC_RE = re.compile("[" + "".join(f"\\U{lo:08x}-\\U{hi:08x}" for lo, hi in _PICTOGRAPHIC) + "]")
_PLACEHOLDER_RE = re.compile(r"lorem|ipsum|acme|john doe|\btask \d\b|^1,234$|^99\.9%$", re.IGNORECASE)
_GENERIC_TITLES = frozenset({"dashboard", "overview", "home"})
_TIME_RE = re.compile(r"\b\d{1,2}:\d{2}\b")
_GRADIENT_RE = re.compile(r"\b(?:repeating-)?(?:linear|radial|conic)-gradient\(", re.IGNORECASE)
_POSITIONED = frozenset({"absolute", "fixed", "sticky"})
_OFFSETS = frozenset({"inset", "inset-block", "inset-inline", "top", "bottom", "left", "right"})
_SIZES = frozenset({"height", "min-height", "block-size", "min-block-size", "width", "min-width", "inline-size",
                    "min-inline-size"})
_INTERACTIVE_TAGS = frozenset({"button", "a", "input", "select"})
_INTERACTIVE_CLASSES = frozenset({"pk-button", "pk-chip", "pk-row"})
_GLASS_PACKS = frozenset({"ios-26", "macos-26"})


@dataclass(frozen=True)
class Finding:
    rule: str
    mids: list[str] = field(default_factory=list)

    @property
    def text(self) -> str:
        return RULES[self.rule]

    def as_dict(self) -> dict:
        return {"rule": self.rule, "text": self.text, "mids": list(self.mids)}


def _mid(element: dict) -> str:
    return element["attrs"].get("data-mid", "")


def _unique(values: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(value for value in values if value))


class _Mock:
    """The tree and rules with the lookups the rules share."""

    def __init__(self, tree: list, rules: list, pack: str, targets: Iterable[str]) -> None:
        self.tree, self.rules, self.pack, self.targets = tree, rules, pack, list(targets) or [pack]
        self.doc = Document(tree)
        # Every declaration that lands on an element: (element, property, value, specificity, order).
        self.declared: list[tuple[dict, str, str, tuple, int]] = []
        self._by_property: dict[tuple[int, str], tuple[tuple, str]] = {}  # the declaration that wins
        order = 0
        for rule in rules:
            matched = self.doc.select(rule["selector"])
            for name, value in rule["declarations"]:
                order += 1
                for element, specificity in matched:
                    self.declared.append((element, name, value, specificity, order))
                    key, held = ("!important" in value, specificity, order), self._by_property.get((id(element), name))
                    if held is None or key >= held[0]:
                        self._by_property[(id(element), name)] = (key, value)

    def texts(self) -> Iterable[tuple[dict, str]]:
        """``(element, text node)`` for every non-blank text node, in document order."""
        for element in self.doc.elements:
            for child in element["children"]:
                if not is_element(child) and child.strip():
                    yield element, child

    def classes(self, element: dict) -> list[str]:
        return element["attrs"].get("class", "").split()

    def winning(self, element: dict, name: str) -> str | None:
        best = self._by_property.get((id(element), name))
        return best[1].replace("!important", "").strip().lower() if best else None

    def state_of(self, element: dict) -> str | None:
        for one in [element, *self.doc.ancestors(element)]:
            if "data-state" in one["attrs"]:
                return one["attrs"]["data-state"]
        return None


def _slop_01(m: _Mock) -> list[str] | None:
    hits = [element for element, text in m.texts() if _PICTOGRAPHIC_RE.search(text)]
    hits += [element for element in m.doc.elements
             if any(_PICTOGRAPHIC_RE.search(value) for value in element["attrs"].values())]
    order = {id(element): index for index, element in enumerate(m.doc.elements)}
    return _unique(_mid(e) for e in sorted(hits, key=lambda e: order[id(e)])) or None


def _slop_02(m: _Mock) -> list[str] | None:
    return _unique(_mid(e) for e in m.doc.elements if "pk-metric" in m.classes(e)
                   and not {"data-window", "data-threshold", "data-action"} & set(e["attrs"])) or None


def _slop_03(m: _Mock) -> list[str] | None:
    return _unique(_mid(element) for element, text in m.texts() if _PLACEHOLDER_RE.search(text.strip())) or None


def _slop_04(m: _Mock) -> list[str] | None:
    hits, failed = [], False
    for element, name, value, _spec, _order in m.declared:
        glass_ok = "pk-chrome" in m.classes(element) and m.pack in _GLASS_PACKS
        if _GRADIENT_RE.search(value) or (name in ("backdrop-filter", "-webkit-backdrop-filter") and not glass_ok):
            hits.append(element)
    for rule in m.rules:  # a gradient that reaches no element is still a gradient in the stylesheet
        failed = failed or any(_GRADIENT_RE.search(value) for _name, value in rule["declarations"])
    hits += [e for e in m.doc.elements if "pk-glass" in m.classes(e)
             and not ("pk-chrome" in m.classes(e) and m.pack in _GLASS_PACKS)]
    order = {id(element): index for index, element in enumerate(m.doc.elements)}
    mids = _unique(_mid(e) for e in sorted(hits, key=lambda e: order[id(e)]))
    return mids if mids or failed else None


def _slop_05(m: _Mock) -> list[str] | None:
    navs = [e for e in m.doc.elements if "pk-nav" in m.classes(e)]
    guarded = {id(one): one for nav in navs for one in [nav, *m.doc.ancestors(nav)]}
    hits = [element for element, name, value, _spec, _order in m.declared if id(element) in guarded and (
        (name == "position" and value.replace("!important", "").strip().lower() in _POSITIONED) or name in _OFFSETS)]
    order = {id(element): index for index, element in enumerate(m.doc.elements)}
    return _unique(_mid(e) for e in sorted(hits, key=lambda e: order[id(e)])) or None


def _slop_06(m: _Mock) -> list[str] | None:
    states = {e["attrs"].get("data-state") for e in m.doc.elements}
    return None if {"empty", "error"} <= states else []


def _slop_07(m: _Mock) -> list[str] | None:
    hits = []
    titled = [e for e in m.doc.elements if _mid(e) == "title"]
    first_h1 = next((e for e in m.doc.elements if e["tag"] == "h1"), None)
    for element in _unique_elements([*titled, *([first_h1] if first_h1 else [])]):
        if " ".join(text_of(element).split()).lower() in _GENERIC_TITLES:
            hits.append(element)
    hits += [element for element, text in m.texts() if "welcome back" in " ".join(text.split()).lower()]
    order = {id(element): index for index, element in enumerate(m.doc.elements)}
    return _unique(_mid(e) for e in sorted(_unique_elements(hits), key=lambda e: order[id(e)])) or None


def _unique_elements(elements: list[dict]) -> list[dict]:
    seen, out = set(), []
    for element in elements:
        if id(element) not in seen:
            seen.add(id(element))
            out.append(element)
    return out


def _css_px(value: str) -> float | None:
    match = re.fullmatch(r"(-?\d*\.?\d+)(px|pt|em|rem|dp)?", value.replace("!important", "").strip().lower())
    if not match:
        return None
    number, unit = float(match.group(1)), match.group(2) or "px"
    if number != 0 and match.group(2) is None:
        return None  # a unitless length is not a length
    return number * {"px": 1.0, "dp": 1.0, "pt": 4 / 3, "em": 16.0, "rem": 16.0}[unit]


def _interactive(m: _Mock, element: dict) -> bool:
    return (element["tag"] in _INTERACTIVE_TAGS and element.get("ns") != "svg"
            or element["attrs"].get("role") == "button" or bool(_INTERACTIVE_CLASSES & set(m.classes(element))))


def _slop_08(m: _Mock) -> list[str] | None:
    floor = max(PACK_FLOORS.get(pack, 0.0) for pack in m.targets)
    hits = [element for element, name, value, _spec, _order in m.declared
            if name in _SIZES and _interactive(m, element) and (px := _css_px(value)) is not None and px < floor]
    order = {id(element): index for index, element in enumerate(m.doc.elements)}
    return _unique(_mid(e) for e in sorted(hits, key=lambda e: order[id(e)])) or None


_COLOR_TOKEN = re.compile(r"#[0-9a-fA-F]{3,8}\b|(?:rgba?|hsla?)\([^)]*\)|\b[a-zA-Z]+\b")


def _slop_09(m: _Mock) -> list[str] | None:
    hues = []
    for rule in m.rules:
        for _name, value in rule["declarations"]:
            stripped = re.sub(r"var\([^)]*\)|\"[^\"]*\"|'[^']*'", " ", value)
            hues += [hue for token in _COLOR_TOKEN.findall(stripped) if (hue := hue_of(token)) is not None]
    if len(hues) < 2:
        return None
    hues.sort()
    gaps = [b - a for a, b in itertools.pairwise(hues)] + [hues[0] + 360 - hues[-1]]
    return [] if 360 - max(gaps) > 40 else None


def _slop_10(m: _Mock) -> list[str] | None:
    hits = []
    for element in m.doc.elements:
        if element["tag"] != "p" and len(" ".join("".join(c for c in element["children"] if not is_element(c)).split())) <= 120:
            continue
        for one in [element, *m.doc.ancestors(element)]:
            align = m.winning(one, "text-align")
            if align is not None and align != "inherit":
                if align == "center":
                    hits.append(element)
                break
    return _unique(_mid(e) for e in hits) or None


def _req_1(m: _Mock) -> list[str] | None:
    for element, text in m.texts():
        if m.state_of(element) in (None, "populated") and len(" ".join(text.split())) > 60:
            return None
    return []


def _req_2(m: _Mock) -> list[str] | None:
    return None if any("data-optional" in e["attrs"] and not text_of(e).strip() for e in m.doc.elements) else []


def _req_3(m: _Mock) -> list[str] | None:
    errors = [e for e in m.doc.elements if e["attrs"].get("data-state") == "error"]
    if any(_TIME_RE.search(text_of(e)) for e in errors):
        return None
    return _unique(_mid(e) for e in errors)


_CHECKS = {"SLOP-01": _slop_01, "SLOP-02": _slop_02, "SLOP-03": _slop_03, "SLOP-04": _slop_04, "SLOP-05": _slop_05,
           "SLOP-06": _slop_06, "SLOP-07": _slop_07, "SLOP-08": _slop_08, "SLOP-09": _slop_09, "SLOP-10": _slop_10,
           "REQ-1": _req_1, "REQ-2": _req_2, "REQ-3": _req_3}


def lint(tree: list, rules: list, *, pack: str, targets: Iterable[str] = (), waived: Iterable[str] = ()) -> list[Finding]:
    """Every failing rule not in *waived*, in rule order. *targets* (default: *pack*) set SLOP-08's floor."""
    skip, mock = set(waived), _Mock(tree, rules, pack, targets)
    findings = []
    for rule, check in _CHECKS.items():
        if rule not in skip and (mids := check(mock)) is not None:
            findings.append(Finding(rule, mids))
    return findings
