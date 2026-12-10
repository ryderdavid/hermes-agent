"""Which elements of a mock's node tree a stylesheet rule reaches (``ui_surfaces/mock.py`` trees).

Enough of CSS selectors for the lint rules to name the elements a declaration lands on: type, ``*``,
classes, attribute selectors, the four combinators, ``:not()``, ``:first-child`` / ``:last-child``.
Any other pseudo-class or pseudo-element is treated as matching, so a rule is never missed because of
state the static mock does not have (``:hover``).
"""

from __future__ import annotations

import functools
import re
from dataclasses import dataclass, field

from .mock import is_element, iter_elements

_TOKEN = re.compile(r"""
    (?P<combinator>\s*[>+~]\s*|\s+)
  | (?P<universal>\*)
  | (?P<type>[A-Za-z][A-Za-z0-9-]*)
  | \.(?P<cls>-?[A-Za-z_][A-Za-z0-9_-]*)
  | \#(?P<id>[A-Za-z0-9_-]+)
  | \[\s*(?P<attr>[A-Za-z_:][A-Za-z0-9_:.-]*)\s*(?:(?P<op>[~|^$*]?=)\s*(?P<value>"[^"]*"|'[^']*'|[^\]\s]+)\s*)?\]
  | (?P<pseudo>::?[A-Za-z-]+(?:\((?P<arg>[^()]*)\))?)
""", re.VERBOSE)


@dataclass
class Compound:
    tag: str | None = None
    classes: list[str] = field(default_factory=list)
    ids: list[str] = field(default_factory=list)
    attrs: list[tuple[str, str | None, str | None]] = field(default_factory=list)
    nots: list[Compound] = field(default_factory=list)
    positions: list[str] = field(default_factory=list)  # first-child, last-child
    pseudo_count: int = 0


@dataclass
class Selector:
    parts: list[tuple[str, Compound]]  # (combinator to the left: "" for the first, " ", ">", "+", "~")
    specificity: tuple[int, int, int]


def _compound_specificity(compound: Compound) -> tuple[int, int, int]:
    inner = [_compound_specificity(one) for one in compound.nots]
    return (len(compound.ids) + sum(s[0] for s in inner),
            len(compound.classes) + len(compound.attrs) + len(compound.positions) + compound.pseudo_count
            + sum(s[1] for s in inner),
            (1 if compound.tag else 0) + sum(s[2] for s in inner))


@functools.lru_cache(maxsize=1024)
def parse_selector(text: str) -> Selector | None:
    """One complex selector, or ``None`` when it cannot be read (it then matches nothing)."""
    parts: list[tuple[str, Compound]] = []
    compound, combinator, position = Compound(), "", 0
    started = False
    text = text.strip()
    while position < len(text):
        match = _TOKEN.match(text, position)
        if match is None:
            return None
        position = match.end()
        if match.group("combinator") is not None:
            if started:
                parts.append((combinator, compound))
                compound, started = Compound(), False
            combinator = match.group("combinator").strip() or " "
            continue
        started = True
        if match.group("type"):
            compound.tag = match.group("type").lower()
        elif match.group("cls"):
            compound.classes.append(match.group("cls"))
        elif match.group("id"):
            compound.ids.append(match.group("id"))
        elif match.group("attr"):
            value = match.group("value")
            if value and value[0] in "\"'":
                value = value[1:-1]
            compound.attrs.append((match.group("attr").lower(), match.group("op"), value))
        elif match.group("pseudo"):
            name = match.group("pseudo").lstrip(":").split("(")[0].lower()
            if name == "not" and match.group("arg") is not None:
                inner = parse_selector(match.group("arg"))
                if inner is None or len(inner.parts) != 1:
                    return None
                compound.nots.append(inner.parts[0][1])
            elif name in ("first-child", "last-child"):
                compound.positions.append(name)
            else:
                compound.pseudo_count += 1
    if not started:
        return None
    parts.append((combinator, compound))
    total = [0, 0, 0]
    for _comb, one in parts:
        for index, value in enumerate(_compound_specificity(one)):
            total[index] += value
    return Selector(parts, tuple(total))


class Document:
    """A tree with parent and sibling links, for matching."""

    def __init__(self, tree: list) -> None:
        self.elements: list[dict] = []
        self.parent: dict[int, dict | None] = {}
        self.siblings: dict[int, list[dict]] = {}
        self.depth: dict[int, int] = {}
        self.classes: dict[int, frozenset] = {}
        self.by_class: dict[str, list[dict]] = {}
        self.by_tag: dict[str, list[dict]] = {}
        self._selected: dict[str, list] = {}
        rows: dict[int, list[dict]] = {0: [node for node in tree if is_element(node)]}
        for element, depth, parent in iter_elements(tree):
            self.elements.append(element)
            self.parent[id(element)] = parent
            self.depth[id(element)] = depth
            if parent is not None and id(parent) not in rows:
                rows[id(parent)] = [child for child in parent["children"] if is_element(child)]
            self.siblings[id(element)] = rows[0 if parent is None else id(parent)]
            self.classes[id(element)] = frozenset(element["attrs"].get("class", "").split())
            self.by_tag.setdefault(element["tag"], []).append(element)
            for name in self.classes[id(element)]:
                self.by_class.setdefault(name, []).append(element)

    def ancestors(self, element: dict):
        parent = self.parent[id(element)]
        while parent is not None:
            yield parent
            parent = self.parent[id(parent)]

    def previous(self, element: dict) -> list[dict]:
        row = self.siblings[id(element)]
        index = next(i for i, one in enumerate(row) if one is element)
        return row[:index][::-1]

    def matches(self, element: dict, selector: Selector, memo: dict | None = None) -> bool:
        """*memo* (one per selector) remembers each (element, part) answer, so the ancestors many
        candidates share are tried once."""
        return self._match_from(element, selector.parts, len(selector.parts) - 1, {} if memo is None else memo)

    def _match_from(self, element: dict, parts, index: int, memo: dict) -> bool:
        key = (id(element), index)
        if key not in memo:
            memo[key] = self._match_uncached(element, parts, index, memo)
        return memo[key]

    def _match_uncached(self, element: dict, parts, index: int, memo: dict) -> bool:
        combinator, compound = parts[index]
        if not self._compound(element, compound):
            return False
        if index == 0:
            return True
        if combinator == ">":
            parent = self.parent[id(element)]
            return parent is not None and self._match_from(parent, parts, index - 1, memo)
        if combinator == " ":
            return any(self._match_from(up, parts, index - 1, memo) for up in self.ancestors(element))
        before = self.previous(element)
        if combinator == "+":
            return bool(before) and self._match_from(before[0], parts, index - 1, memo)
        return any(self._match_from(one, parts, index - 1, memo) for one in before)

    def _compound(self, element: dict, compound: Compound) -> bool:
        attrs = element["attrs"]
        if compound.tag and element["tag"] != compound.tag:
            return False
        if compound.ids:
            return False  # a mock has no id attributes
        if not self.classes[id(element)].issuperset(compound.classes):
            return False
        for name, op, value in compound.attrs:
            if name not in attrs or not _attr_ok(attrs[name], op, value):
                return False
        row = self.siblings[id(element)]
        if "first-child" in compound.positions and row[0] is not element:
            return False
        if "last-child" in compound.positions and row[-1] is not element:
            return False
        return not any(self._compound(element, inner) for inner in compound.nots)

    def select(self, selector_list: str) -> list[tuple[dict, tuple[int, int, int]]]:
        """``(element, specificity of the most specific selector that reached it)`` in document order."""
        if selector_list in self._selected:
            return self._selected[selector_list]
        reached: dict[int, tuple[int, int, int]] = {}
        for selector in (parse_selector(part) for part in selector_list.split(",")):
            if selector is None or any(not self._candidates(compound) for _comb, compound in selector.parts):
                continue  # a part that no element could ever match
            memo: dict = {}
            for element in self._candidates(selector.parts[-1][1]):
                if self.matches(element, selector, memo) and selector.specificity > reached.get(id(element), (-1, -1, -1)):
                    reached[id(element)] = selector.specificity
        out = [(element, reached[id(element)]) for element in self.elements if id(element) in reached]
        self._selected[selector_list] = out
        return out

    def _candidates(self, compound: Compound) -> list[dict]:
        """Elements the rightmost compound could reach, from the class or tag index."""
        if compound.classes:
            return min((self.by_class.get(name, []) for name in compound.classes), key=len)
        if compound.tag:
            return self.by_tag.get(compound.tag, [])
        return self.elements


def _attr_ok(actual: str, op: str | None, value: str | None) -> bool:
    if op is None:
        return True
    value = value or ""
    return {"=": actual == value, "~=": value in actual.split(), "|=": actual == value or actual.startswith(value + "-"),
            "^=": bool(value) and actual.startswith(value), "$=": bool(value) and actual.endswith(value),
            "*=": bool(value) and value in actual}[op]
