"""``data-mid`` patches on a mock (openspec mock-studio design MS6).

A batch of operations applies to a copy of the stored tree and rules, in order, and only a batch whose every
operation applies is kept. Inserted subtrees go through the structural checks S1-S3 (``mock.parse_html``),
and the whole result through the limits and ``data-mid`` identity again (``mock.check_tree``); the caller
lints it. An operation that names a ``data-mid`` the mock does not have is refused with the nearest known ids.
"""

from __future__ import annotations

import copy
import difflib
import re
from dataclasses import dataclass, field

from . import mock

OPS = {
    "replace_text": ({"mid", "value"}, set()),
    "set_attr": ({"mid", "name", "value"}, set()),
    "remove_attr": ({"mid", "name"}, set()),
    "replace_subtree": ({"mid", "html"}, set()),
    "insert_subtree": ({"parent_mid", "html"}, {"index", "before_mid"}),
    "remove": ({"mid"}, set()),
    "move": ({"mid", "parent_mid", "index"}, set()),
    "set_css": ({"css"}, set()),
}
MAX_OPS_PER_BATCH = 100
_ATTR_NAME = re.compile(r"[A-Za-z][A-Za-z0-9:._-]{0,63}")
NEAREST = 5


class PatchRefused(Exception):
    """An operation cannot apply. ``code`` is ``invalid_op`` or ``unknown_mid``; ``index`` the operation."""

    def __init__(self, code: str, message: str, **data) -> None:
        self.code, self.message, self.data = code, message, data
        super().__init__(code)


@dataclass
class Patched:
    tree: list
    rules: list
    removed_mids: list[str] = field(default_factory=list)
    changed_mids: list[str] = field(default_factory=list)
    added_mids: list[str] = field(default_factory=list)
    css_changed: bool = False


class _Index:
    def __init__(self, tree: list) -> None:
        self.tree = tree
        self.where: dict[str, tuple[dict, list, dict | None]] = {}
        self._walk(tree, None)

    def _walk(self, nodes: list, parent: dict | None) -> None:
        for node in nodes:
            if mock.is_element(node):
                self.where[node["attrs"].get("data-mid", "")] = (node, nodes, parent)
                self._walk(node["children"], node)

    def find(self, mid, index: int, key: str = "mid") -> tuple[dict, list, dict | None]:
        if not isinstance(mid, str) or mid not in self.where:
            nearest = difflib.get_close_matches(str(mid), list(self.where), n=NEAREST, cutoff=0.0)
            raise PatchRefused("unknown_mid", f"Operation {index}: no element has data-mid {mid!r}. Nearest: "
                               f"{', '.join(nearest) or 'none'}.", index=index, mid=mid, field=key, nearest=nearest)
        return self.where[mid]


def _element_children(element_or_tree) -> list:
    nodes = element_or_tree if isinstance(element_or_tree, list) else element_or_tree["children"]
    return [node for node in nodes if mock.is_element(node)]


def _position(nodes: list, element_index: int) -> int:
    """The list position before the element child number *element_index* (or the end)."""
    seen = 0
    for position, node in enumerate(nodes):
        if mock.is_element(node):
            if seen == element_index:
                return position
            seen += 1
    return len(nodes)


def _subtree(html, index: int, svg: bool) -> list:
    if not isinstance(html, str):
        raise PatchRefused("invalid_op", f"Operation {index}: html must be a string.", index=index)
    wrapped = f"<svg>{html}</svg>" if svg else html
    nodes = mock.parse_html(wrapped)
    if svg:
        nodes = nodes[0]["children"] if nodes and mock.is_element(nodes[0]) else []
    elements = [node for node in nodes if mock.is_element(node)]
    if not elements or any(not mock.is_element(node) and node.strip() for node in nodes):
        raise PatchRefused("invalid_op", f"Operation {index}: html must be one or more elements.", index=index)
    return elements


def _check_op(op, index: int) -> str:
    if not isinstance(op, dict) or op.get("op") not in OPS:
        raise PatchRefused("invalid_op", f"Operation {index}: op must be one of {', '.join(OPS)}.", index=index)
    required, optional = OPS[op["op"]]
    keys = set(op) - {"op"}
    if missing := sorted(required - keys):
        raise PatchRefused("invalid_op", f"Operation {index} ({op['op']}) needs {', '.join(missing)}.", index=index)
    if unknown := sorted(keys - required - optional):
        raise PatchRefused("invalid_op", f"Operation {index} ({op['op']}) does not take {', '.join(unknown)}.",
                           index=index)
    if op["op"] == "insert_subtree" and ("index" in op) == ("before_mid" in op):
        raise PatchRefused("invalid_op", f"Operation {index} (insert_subtree) needs index or before_mid, not both.",
                           index=index)
    return op["op"]


def _int(value, index: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise PatchRefused("invalid_op", f"Operation {index}: index must be a whole number from 0.", index=index)
    return value


def _replace_text(ix: _Index, op: dict, index: int) -> None:
    element, _siblings, _parent = ix.find(op["mid"], index)
    if not isinstance(op["value"], str):
        raise PatchRefused("invalid_op", f"Operation {index}: value must be a string.", index=index)
    children = element["children"]
    first = next((pos for pos, node in enumerate(children) if not mock.is_element(node)), len(children))
    kept = [node for node in children if mock.is_element(node)]
    kept.insert(sum(1 for node in children[:first] if mock.is_element(node)), op["value"])
    element["children"] = [node for node in kept if node != ""]


def _set_attr(ix: _Index, op: dict, index: int) -> None:
    element, _siblings, _parent = ix.find(op["mid"], index)
    name, value = op["name"], op["value"]
    if not isinstance(name, str) or not isinstance(value, str):
        raise PatchRefused("invalid_op", f"Operation {index}: name and value must be strings.", index=index)
    if name == "data-mid":
        raise PatchRefused("invalid_op", f"Operation {index}: data-mid cannot change; remove the element and insert "
                           "a new one.", index=index)
    if not _ATTR_NAME.fullmatch(name):
        raise PatchRefused("invalid_op", f"Operation {index}: {name!r} is not an attribute name.", index=index)
    # The attribute goes through the same S1 and allowlist checks as markup, on a one-element probe.
    escaped = value.replace("&", "&amp;").replace('"', "&quot;")
    probe = f'<{element["tag"]} {name}="{escaped}" data-mid="x"></{element["tag"]}>'
    parsed = _subtree(probe, index, element.get("ns") == "svg")[0]
    (key,) = set(parsed["attrs"]) - {"data-mid"}
    element["attrs"][key] = parsed["attrs"][key]


def _remove_attr(ix: _Index, op: dict, index: int) -> None:
    element, _siblings, _parent = ix.find(op["mid"], index)
    if op["name"] == "data-mid":
        raise PatchRefused("invalid_op", f"Operation {index}: data-mid cannot be removed.", index=index)
    element["attrs"].pop(op["name"], None)


def _replace_subtree(ix: _Index, op: dict, index: int) -> None:
    element, siblings, _parent = ix.find(op["mid"], index)
    position = next(pos for pos, node in enumerate(siblings) if node is element)
    siblings[position:position + 1] = _subtree(op["html"], index, element.get("ns") == "svg")


def _insert_subtree(ix: _Index, op: dict, index: int) -> None:
    parent, _siblings, _grand = ix.find(op["parent_mid"], index, "parent_mid")
    nodes, svg = parent["children"], parent.get("ns") == "svg"
    if "before_mid" in op:
        before, before_siblings, _owner = ix.find(op["before_mid"], index, "before_mid")
        if before_siblings is not nodes:
            raise PatchRefused("invalid_op", f"Operation {index}: {op['before_mid']} is not a child of "
                               f"{op['parent_mid']}.", index=index)
        position = next(pos for pos, node in enumerate(nodes) if node is before)
    else:
        at = _int(op["index"], index)
        if at > len(_element_children(parent)):
            raise PatchRefused("invalid_op", f"Operation {index}: {op['parent_mid']} has only "
                               f"{len(_element_children(parent))} element children.", index=index)
        position = _position(nodes, at)
    nodes[position:position] = _subtree(op["html"], index, svg)


def _remove(ix: _Index, op: dict, index: int) -> None:
    element, siblings, _parent = ix.find(op["mid"], index)
    siblings[:] = [node for node in siblings if node is not element]


def _move(ix: _Index, op: dict, index: int) -> None:
    element, siblings, _parent = ix.find(op["mid"], index)
    target, _target_siblings, _grand = ix.find(op["parent_mid"], index, "parent_mid")
    if target is element or any(e is target for e, _d, _p in mock.iter_elements(element["children"])):
        raise PatchRefused("invalid_op", f"Operation {index}: an element cannot move into itself.", index=index)
    at = _int(op["index"], index)
    siblings[:] = [node for node in siblings if node is not element]
    if at > len(_element_children(target)):
        raise PatchRefused("invalid_op", f"Operation {index}: {op['parent_mid']} has only "
                           f"{len(_element_children(target))} other element children.", index=index)
    if (target.get("ns") == "svg") != (element.get("ns") == "svg"):
        raise PatchRefused("invalid_op", f"Operation {index}: SVG and HTML elements cannot change places.", index=index)
    target["children"].insert(_position(target["children"], at), element)


_APPLY = {"replace_text": _replace_text, "set_attr": _set_attr, "remove_attr": _remove_attr,
          "replace_subtree": _replace_subtree, "insert_subtree": _insert_subtree, "remove": _remove, "move": _move}


def _signature(element: dict) -> tuple:
    return (element["tag"], tuple(sorted(element["attrs"].items())), mock.own_text(element),
            tuple(child["attrs"].get("data-mid") for child in element["children"] if mock.is_element(child)))


def diff(before: list, after: list) -> tuple[list[str], list[str], list[str]]:
    """``(changed, added, removed)`` data-mids between two trees, each in document order."""
    old = {e["attrs"].get("data-mid"): e for e, _d, _p in mock.iter_elements(before)}
    new = {e["attrs"].get("data-mid"): e for e, _d, _p in mock.iter_elements(after)}
    changed = [mid for mid in new if mid in old and _signature(old[mid]) != _signature(new[mid])]
    return changed, [mid for mid in new if mid not in old], [mid for mid in old if mid not in new]


def apply_ops(tree: list, rules: list, ops) -> Patched:
    """Apply *ops* to copies of *tree* and *rules*. Raises :class:`PatchRefused` or ``mock.FragmentRefused``;
    the inputs are never changed."""
    if not isinstance(ops, list):
        raise PatchRefused("invalid_op", "ops must be a list of operations.")
    if len(ops) > MAX_OPS_PER_BATCH:
        raise PatchRefused("invalid_op", f"A batch holds at most {MAX_OPS_PER_BATCH} operations.")
    work, new_rules, css_changed = copy.deepcopy(tree), rules, False
    for index, op in enumerate(ops):
        kind = _check_op(op, index)
        if kind == "set_css":
            if not isinstance(op["css"], str):
                raise PatchRefused("invalid_op", f"Operation {index}: css must be a string.", index=index)
            new_rules, css_changed = mock.parse_css(op["css"]), True
        else:
            _APPLY[kind](_Index(work), op, index)
    mock.check_tree(work)
    mock.check_size(work, new_rules)
    changed, added, removed = diff(tree, work)
    return Patched(work, new_rules if css_changed else copy.deepcopy(rules), removed, changed, added,
                   css_changed and new_rules != rules)
