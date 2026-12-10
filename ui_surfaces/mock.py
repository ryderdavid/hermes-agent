"""MockStudio fragments (docs/ui-surfaces.md, part "Mock"; openspec mock-studio design MS1, MS2).

The model sends one scriptless HTML/CSS fragment. The gateway parses it with a real HTML tokenizer into a
**node tree** and the stylesheet into a **rule list**, and refuses the fragment outright when it fails a
structural check: S1 executable or loading content, S2 element identity (``data-mid``), S3 size, shape and
allowlists. The app only ever receives the tree and the rules and builds them with element and CSSOM
APIs, so no model string reaches a markup sink.

A node is a JSON value: an element ``{"tag", "attrs", "children"}`` (with ``"ns": "svg"`` inside an
``svg``) or a text string. The tree is the list of top-level nodes. A rule is ``{"selector",
"declarations": [[property, value], ...]}``.

S1 is checked on the token stream before any tree is built (an HTML5 tree builder would silently drop a
stray ``<frame>``), so it takes precedence: the same element outside the S3 allowlist reports S1.
"""

from __future__ import annotations

import hashlib
import html as html_lib
import json
import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any, Iterator

RENDERER = "mock"
VERSION = "1"

# The four bundled token packs (design MS4) and their touch-target floors in CSS pixels (MS3, SLOP-08).
PACKS = {"android-m3e": "m3e.css", "ios-26": "ios26.css", "macos-26": "macos26.css", "web-saas": "websaas.css"}
PACK_FLOORS = {"android-m3e": 48.0, "ios-26": 44.0, "macos-26": 22.0, "web-saas": 28.0}
PACK_LABELS = {"android-m3e": "Android", "ios-26": "iOS", "macos-26": "macOS", "web-saas": "Web"}

MAX_FRAGMENT_BYTES = 65536
MAX_ELEMENTS = 400
MAX_DEPTH = 32
MAX_TEXT_CHARS = 2000
MAX_SELECTOR_CHARS = 300
MID_RE = re.compile(r"[a-z][a-z0-9_-]{0,47}")
# Inputs far past the limit are refused before they are tokenized at all.
_HARD_INPUT_BYTES = 4 * MAX_FRAGMENT_BYTES

SVG_NS = "http://www.w3.org/2000/svg"
STATES = ("populated", "loading", "empty", "error")

# ── allowlists ───────────────────────────────────────────────────────────────────────────────

# Elements that execute or load something: refused as S1 wherever they appear.
S1_ELEMENTS = frozenset({"script", "iframe", "frame", "frameset", "object", "embed", "link", "meta", "base",
                         "template", "applet", "portal", "style", "noembed", "param"})
HTML_ELEMENTS = frozenset({
    "a", "abbr", "article", "aside", "b", "blockquote", "br", "button", "caption", "code", "col", "colgroup",
    "dd", "del", "details", "dfn", "div", "dl", "dt", "em", "fieldset", "figcaption", "figure", "footer", "h1",
    "h2", "h3", "h4", "h5", "h6", "header", "hr", "i", "img", "input", "ins", "kbd", "label", "legend", "li",
    "main", "mark", "meter", "nav", "ol", "optgroup", "option", "output", "p", "pre", "progress", "q", "s",
    "samp", "section", "select", "small", "span", "strong", "sub", "summary", "sup", "table", "tbody", "td",
    "textarea", "tfoot", "th", "thead", "time", "tr", "u", "ul", "var", "wbr"})
SVG_ELEMENTS = frozenset({"svg", "g", "path", "rect", "circle", "ellipse", "line", "polyline", "polygon", "text",
                          "tspan", "a"})
VOID_ELEMENTS = frozenset({"br", "col", "hr", "img", "input", "wbr"})

GLOBAL_ATTRS = frozenset({"class", "role", "title", "lang", "dir"})
_DATA_ATTR = re.compile(r"data-[a-z0-9][a-z0-9._-]{0,47}")
_ARIA_ATTR = re.compile(r"aria-[a-z]{2,24}")
ELEMENT_ATTRS: dict[str, frozenset] = {
    "a": frozenset({"href"}),
    "img": frozenset({"src", "alt", "width", "height"}),
    "time": frozenset({"datetime"}), "del": frozenset({"datetime"}), "ins": frozenset({"datetime"}),
    "button": frozenset({"type", "disabled", "value"}),
    "input": frozenset({"type", "value", "placeholder", "checked", "disabled", "readonly", "min", "max", "step",
                        "size", "maxlength", "name"}),
    "textarea": frozenset({"rows", "cols", "placeholder", "disabled", "readonly", "maxlength", "name"}),
    "select": frozenset({"disabled", "multiple", "size", "name"}),
    "option": frozenset({"value", "selected", "disabled", "label"}),
    "optgroup": frozenset({"label", "disabled"}),
    "fieldset": frozenset({"disabled"}),
    "meter": frozenset({"value", "min", "max", "low", "high", "optimum"}),
    "progress": frozenset({"value", "max"}),
    "ol": frozenset({"start", "reversed", "type"}), "li": frozenset({"value"}),
    "td": frozenset({"colspan", "rowspan"}), "th": frozenset({"colspan", "rowspan", "scope", "abbr"}),
    "col": frozenset({"span"}), "colgroup": frozenset({"span"}),
    "details": frozenset({"open"}),
}
_SVG_PRESENTATION = frozenset({
    "fill", "stroke", "stroke-width", "stroke-linecap", "stroke-linejoin", "stroke-dasharray", "stroke-dashoffset",
    "stroke-opacity", "fill-opacity", "fill-rule", "opacity", "transform", "vector-effect"})
SVG_ATTRS: dict[str, frozenset] = {
    "svg": frozenset({"viewbox", "width", "height", "preserveaspectratio"}),
    "g": frozenset(),
    "path": frozenset({"d", "pathlength"}),
    "rect": frozenset({"x", "y", "width", "height", "rx", "ry"}),
    "circle": frozenset({"cx", "cy", "r"}),
    "ellipse": frozenset({"cx", "cy", "rx", "ry"}),
    "line": frozenset({"x1", "y1", "x2", "y2"}),
    "polyline": frozenset({"points"}), "polygon": frozenset({"points"}),
    "text": frozenset({"x", "y", "dx", "dy", "text-anchor", "dominant-baseline", "font-size", "font-weight"}),
    "tspan": frozenset({"x", "y", "dx", "dy", "text-anchor", "dominant-baseline", "font-size", "font-weight"}),
    "a": frozenset({"href"}),
}
# The tokenizer lowercases attribute names; SVG is case-sensitive, so these get their case back.
SVG_ATTR_CASE = {"viewbox": "viewBox", "preserveaspectratio": "preserveAspectRatio", "pathlength": "pathLength"}
# Attributes whose value the browser would load or navigate to.
URL_ATTRS = frozenset({"href", "src", "xlink:href", "action", "formaction", "poster", "data", "srcset", "background",
                       "cite", "longdesc", "ping", "manifest", "codebase", "usemap", "lowsrc", "dynsrc", "srcdoc"})

CSS_PROPERTIES = frozenset({
    # layout
    "display", "position", "top", "right", "bottom", "left", "inset", "inset-block", "inset-inline", "z-index",
    "flex", "flex-direction", "flex-wrap", "flex-flow", "flex-grow", "flex-shrink", "flex-basis", "order",
    "grid", "grid-template", "grid-template-columns", "grid-template-rows", "grid-template-areas", "grid-area",
    "grid-column", "grid-row", "grid-column-start", "grid-column-end", "grid-row-start", "grid-row-end",
    "grid-auto-flow", "grid-auto-columns", "grid-auto-rows", "gap", "row-gap", "column-gap",
    "align-items", "align-content", "align-self", "justify-items", "justify-content", "justify-self",
    "place-items", "place-content", "place-self",
    "width", "height", "min-width", "min-height", "max-width", "max-height", "inline-size", "block-size",
    "min-inline-size", "min-block-size", "max-inline-size", "max-block-size", "aspect-ratio", "box-sizing",
    "margin", "margin-top", "margin-right", "margin-bottom", "margin-left", "margin-block", "margin-inline",
    "margin-block-start", "margin-block-end", "margin-inline-start", "margin-inline-end",
    "padding", "padding-top", "padding-right", "padding-bottom", "padding-left", "padding-block",
    "padding-inline", "padding-block-start", "padding-block-end", "padding-inline-start", "padding-inline-end",
    "overflow", "overflow-x", "overflow-y", "object-fit", "object-position", "vertical-align",
    # text
    "color", "font", "font-family", "font-size", "font-weight", "font-style", "font-variant",
    "font-variant-numeric", "font-feature-settings", "line-height", "letter-spacing", "word-spacing",
    "text-align", "text-transform", "text-decoration", "text-decoration-line", "text-decoration-color",
    "text-decoration-style", "text-overflow", "text-indent", "white-space", "word-break", "overflow-wrap",
    "hyphens", "line-clamp", "-webkit-line-clamp", "-webkit-box-orient", "tab-size",
    # visual
    "background", "background-color", "background-image", "background-size", "background-position",
    "background-repeat", "background-clip", "border", "border-top", "border-right", "border-bottom",
    "border-left", "border-block", "border-inline", "border-block-start", "border-block-end",
    "border-inline-start", "border-inline-end", "border-width", "border-style", "border-color",
    "border-top-color", "border-right-color", "border-bottom-color", "border-left-color", "border-radius",
    "border-top-left-radius", "border-top-right-radius", "border-bottom-left-radius",
    "border-bottom-right-radius", "outline", "outline-offset", "outline-color", "outline-width",
    "outline-style", "box-shadow", "opacity", "visibility", "filter", "backdrop-filter",
    "-webkit-backdrop-filter", "transform", "transform-origin", "cursor", "pointer-events", "user-select",
    "list-style", "list-style-type", "list-style-position", "border-collapse", "border-spacing", "table-layout",
    "caption-side", "accent-color",
    # svg
    "fill", "fill-opacity", "fill-rule", "stroke", "stroke-width", "stroke-linecap", "stroke-linejoin",
    "stroke-dasharray", "stroke-dashoffset", "stroke-opacity", "vector-effect"})
_SELECTOR_RE = re.compile(r"[A-Za-z0-9_\-.\[\]=\"' >+~*:(),|^$#]+")
_VAR_RE = re.compile(r"var\(\s*(--[A-Za-z0-9_-]*)")


# ── refusals ─────────────────────────────────────────────────────────────────────────────────

class FragmentRefused(Exception):
    """A structural check failed. ``check`` is S1, S2 or S3; ``vector`` names what was found; ``message``
    goes back to the model; ``data`` carries the specifics (``mids``, ``limit``, ``count``, ...)."""

    def __init__(self, check: str, vector: str, message: str, **data: Any) -> None:
        self.check, self.vector, self.message, self.data = check, vector, message, data
        super().__init__(f"{check} {vector}")

    def as_dict(self) -> dict:
        return {"check": self.check, "vector": self.vector, "message": self.message, **self.data}


def _s1(vector: str, message: str, **data) -> FragmentRefused:
    return FragmentRefused("S1", vector, f"Executable or loading content: {message}", **data)


def _s3(vector: str, message: str, **data) -> FragmentRefused:
    return FragmentRefused("S3", vector, message, **data)


# ── URLs and CSS values ─────────────────────────────────────────────────────────────────────

_CONTROL = re.compile(r"[\x00-\x20\x7f]+")


def url_vector(value: str) -> str | None:
    """``None`` for a value a mock may carry (``#fragment`` or ``data:image/...``), else the S1 vector."""
    compact = _CONTROL.sub("", html_lib.unescape(value or "")).lower()
    if compact.startswith("#") or compact.startswith("data:image/"):
        return None
    for scheme in ("javascript", "vbscript", "https", "http", "file", "blob"):
        if compact.startswith(scheme + ":"):
            return f"url_{scheme}"
    if compact.startswith("data:"):
        return "url_data_not_image"
    return "url_other"


_URL_HINT = "only data:image/... URLs and #fragment links are allowed in a mock"


def _decode_css_escapes(text: str) -> str:
    def one(match: re.Match) -> str:
        hexa = match.group(1)
        if hexa:
            try:
                return chr(int(hexa, 16))
            except (ValueError, OverflowError):
                return ""
        return match.group(2)
    return re.sub(r"\\(?:([0-9a-fA-F]{1,6})\s?|(.))", one, text)


def _strip_comments(css: str) -> str:
    return re.sub(r"/\*.*?(\*/|\Z)", " ", css, flags=re.DOTALL)


def css_s1(css: str, *, where: str = "stylesheet") -> None:
    """Raise S1 for CSS that imports, loads fonts, evaluates or loads a URL (escapes decoded first)."""
    text = _decode_css_escapes(_strip_comments(css)).lower()
    compact = _CONTROL.sub("", text)
    if "@import" in compact:
        raise _s1("css_import", f"@import in the {where}.")
    if "@font-face" in compact:
        raise _s1("css_font_face", f"@font-face in the {where}: use the pack's fonts.")
    if "expression(" in compact:
        raise _s1("css_expression", f"expression() in the {where}.")
    if re.search(r"(^|[;{\s])(behavior|-moz-binding)\s*:", text):
        raise _s1("css_behavior", f"behavior or -moz-binding in the {where}.")
    if "javascript:" in compact or "vbscript:" in compact:
        raise _s1("css_url", f"a script URL in the {where}.")
    for match in re.finditer(r"url\(\s*([\"']?)(.*?)\1\s*\)", text, flags=re.DOTALL):
        if not _CONTROL.sub("", match.group(2)).startswith("data:image/"):
            raise _s1("css_url", f"url() in the {where}: {_URL_HINT}.")
    if re.search(r"url\(", compact) or "image-set(" in compact:
        raise _s1("css_url", f"an unclosed url() or image-set() in the {where}.")


# ── the node tree ────────────────────────────────────────────────────────────────────────────

def is_element(node: Any) -> bool:
    return isinstance(node, dict)


def iter_elements(nodes: list, depth: int = 1, parent: dict | None = None) -> Iterator[tuple[dict, int, dict | None]]:
    """``(element, depth, parent)`` in document order; top-level elements have depth 1."""
    for node in nodes:
        if is_element(node):
            yield node, depth, parent
            yield from iter_elements(node["children"], depth + 1, node)


def mids(nodes: list) -> list[str]:
    return [element["attrs"].get("data-mid", "") for element, _depth, _parent in iter_elements(nodes)]


def text_of(node: Any) -> str:
    """All text under a node, as ``textContent`` gives it."""
    if not is_element(node):
        return node
    return "".join(text_of(child) for child in node["children"])


def own_text(element: dict) -> str:
    return "".join(child for child in element["children"] if not is_element(child))


class _Tokens(HTMLParser):
    """The fragment as a token stream: ``("start", tag, attrs, closed)``, ``("end", tag)``, ``("text", data)``.
    Comments, doctypes and processing instructions are dropped."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tokens: list[tuple] = []

    def handle_starttag(self, tag, attrs):
        self.tokens.append(("start", tag, [(name, value if value is not None else "") for name, value in attrs], False))

    def handle_startendtag(self, tag, attrs):
        self.tokens.append(("start", tag, [(name, value if value is not None else "") for name, value in attrs], True))

    def handle_endtag(self, tag):
        self.tokens.append(("end", tag))

    def handle_data(self, data):
        if self.tokens and self.tokens[-1][0] == "text":
            self.tokens[-1] = ("text", self.tokens[-1][1] + data)
        else:
            self.tokens.append(("text", data))


def _tokens(html: str) -> list[tuple]:
    parser = _Tokens()
    parser.feed(html)
    parser.close()
    return parser.tokens


def _check_s1_tokens(tokens: list[tuple]) -> None:
    svg_depth = 0  # only names the vector: inside an <svg> the same finding reads as its SVG form
    for token in tokens:
        if token[0] == "end" and token[1] == "svg":
            svg_depth = max(0, svg_depth - 1)
        if token[0] != "start":
            continue
        _kind, tag, attrs, closed = token
        if tag == "svg" and not closed:
            svg_depth += 1
        svg = svg_depth > 0
        if tag in S1_ELEMENTS:
            raise _s1(tag, f"<{tag}> is not allowed in a mock.", element=tag)
        names = {name for name, _value in attrs}
        if tag == "form" and "action" in names:
            raise _s1("form_action", "a form action.", element=tag)
        for name, value in attrs:
            if name.startswith("on"):
                raise _s1("on_attribute_svg" if svg else "on_attribute",
                          f"the event handler attribute {name} on <{tag}>.", attribute=name)
            if name in URL_ATTRS and (vector := url_vector(value)) is not None:
                raise _s1("url_svg_href" if svg else vector, f"{name}={value[:60]!r} on <{tag}>: {_URL_HINT}.",
                          attribute=name)
            lowered = _CONTROL.sub("", html_lib.unescape(value)).lower()
            if "javascript:" in lowered or "vbscript:" in lowered:
                raise _s1("url_javascript", f"a script URL in {name} on <{tag}>.", attribute=name)
            if "url(" in lowered or name == "style":
                css_s1(value, where=f"{name} attribute of <{tag}>")


def _element_attrs(tag: str, svg: bool, attrs: list[tuple[str, str]]) -> dict[str, str]:
    allowed = (SVG_ATTRS.get(tag, frozenset()) | _SVG_PRESENTATION) if svg else ELEMENT_ATTRS.get(tag, frozenset())
    out: dict[str, str] = {}
    for name, value in attrs:
        if svg and name == "xmlns" and value == SVG_NS:
            continue  # the page creates SVG elements in their namespace anyway
        if not (name in GLOBAL_ATTRS or name in allowed or _DATA_ATTR.fullmatch(name) or _ARIA_ATTR.fullmatch(name)):
            raise _s3("attribute_not_allowed", f"The attribute {name} is not allowed on <{tag}> in a mock "
                      "(no style or id: use classes and the stylesheet).", attribute=name, element=tag)
        out[SVG_ATTR_CASE.get(name, name) if svg else name] = value
    return out


def _build(tokens: list[tuple]) -> list:
    """The tree from an S1-clean token stream; S3 allowlist and per-node limits are checked here."""
    root: dict = {"tag": "#root", "attrs": {}, "children": []}
    stack = [root]
    for token in tokens:
        kind = token[0]
        if kind == "text":
            text = token[1]
            if not text.strip():
                if stack[-1]["children"] and len(stack) > 1:
                    stack[-1]["children"].append(" ")
                continue
            if len(text) > MAX_TEXT_CHARS:
                raise _s3("long_text", f"A text node has {len(text)} characters; the limit is {MAX_TEXT_CHARS}.",
                          limit=MAX_TEXT_CHARS, length=len(text))
            stack[-1]["children"].append(text)
        elif kind == "start":
            _kind, tag, attrs, closed = token
            svg = any(node.get("ns") == "svg" for node in stack[1:]) or tag == "svg"
            if tag not in (SVG_ELEMENTS if svg else HTML_ELEMENTS):
                raise _s3("element_not_allowed", f"<{tag}> is not allowed in a mock.", element=tag)
            element: dict = {"tag": tag, "attrs": _element_attrs(tag, svg, attrs), "children": []}
            if svg:
                element["ns"] = "svg"
            stack[-1]["children"].append(element)
            if not closed and not (tag in VOID_ELEMENTS and not svg):
                stack.append(element)
        else:
            tag = token[1]
            for index in range(len(stack) - 1, 0, -1):
                if stack[index]["tag"] == tag:
                    del stack[index:]
                    break
    tree = root["children"]
    while tree and not is_element(tree[-1]):
        if tree[-1].strip():
            break
        tree.pop()
    return tree


def check_tree(tree: list) -> None:
    """S3 limits over a whole tree, then S2 identity (missing, malformed, duplicate ``data-mid``)."""
    count, deepest = 0, 0
    for _element, depth, _parent in iter_elements(tree):
        count += 1
        deepest = max(deepest, depth)
    if count > MAX_ELEMENTS:
        raise _s3("too_many_elements", f"The fragment has {count} elements; the limit is {MAX_ELEMENTS}.",
                  limit=MAX_ELEMENTS, count=count)
    if deepest > MAX_DEPTH:
        raise _s3("too_deep", f"The fragment is {deepest} levels deep; the limit is {MAX_DEPTH}.",
                  limit=MAX_DEPTH, depth=deepest)
    for element, _depth, _parent in iter_elements(tree):
        for child in element["children"]:
            if not is_element(child) and len(child) > MAX_TEXT_CHARS:
                raise _s3("long_text", f"A text node has {len(child)} characters; the limit is {MAX_TEXT_CHARS}.",
                          limit=MAX_TEXT_CHARS, length=len(child))
    seen: dict[str, int] = {}
    missing, malformed = [], []
    for element, _depth, parent in iter_elements(tree):
        mid = element["attrs"].get("data-mid")
        if mid is None:
            missing.append(f"<{element['tag']}>" + (f" in {parent['attrs'].get('data-mid')}" if parent else ""))
        elif not MID_RE.fullmatch(mid):
            malformed.append(mid)
        else:
            seen[mid] = seen.get(mid, 0) + 1
    if missing:
        raise FragmentRefused("S2", "missing_mid", "Every element needs a data-mid (a lowercase letter, then up to 47 "
                              f"lowercase letters, digits, _ or -). Missing on: {', '.join(missing[:10])}.",
                              mids=[], elements=missing[:10])
    if malformed:
        raise FragmentRefused("S2", "bad_mid_pattern", "A data-mid must be a lowercase letter, then up to 47 "
                              f"lowercase letters, digits, _ or -: {', '.join(map(repr, malformed[:10]))}.",
                              mids=malformed[:10])
    if duplicates := [mid for mid, times in seen.items() if times > 1]:
        raise FragmentRefused("S2", "duplicate_mid", f"Each data-mid must be unique in the mock: "
                              f"{', '.join(duplicates[:10])} {'is' if len(duplicates) == 1 else 'are'} used twice.",
                              mids=duplicates[:10])


def parse_html(html: str) -> list:
    """S1 then S3 allowlist for one HTML string; the tree. Limits and S2 are the caller's (:func:`check_tree`)."""
    if not isinstance(html, str):
        raise _s3("not_text", "html must be a string.")
    if len(html.encode("utf-8")) > _HARD_INPUT_BYTES:
        raise _s3("oversized", f"The fragment is over {MAX_FRAGMENT_BYTES} bytes.", limit_bytes=MAX_FRAGMENT_BYTES)
    tokens = _tokens(html)
    _check_s1_tokens(tokens)
    return _build(tokens)


# ── the rule list ────────────────────────────────────────────────────────────────────────────

def _split_top(text: str, separator: str) -> list[str]:
    parts, depth, quote, start = [], 0, "", 0
    for index, char in enumerate(text):
        if quote:
            quote = "" if char == quote else quote
        elif char in "\"'":
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")":
            depth = max(0, depth - 1)
        elif char == separator and depth == 0:
            parts.append(text[start:index])
            start = index + 1
    parts.append(text[start:])
    return parts


def _declarations(block: str) -> list[list[str]]:
    out = []
    for part in _split_top(block, ";"):
        if not part.strip():
            continue
        if ":" not in part:
            raise _s3("css_malformed", f"Not a declaration: {part.strip()[:60]!r}.")
        name, value = part.split(":", 1)
        name, value = name.strip().lower(), " ".join(value.split())
        if name not in CSS_PROPERTIES:
            raise _s3("css_property_not_allowed", f"The CSS property {name} is not allowed in a mock.", property=name)
        if not value:
            raise _s3("css_malformed", f"{name} has no value.")
        for variable in _VAR_RE.findall(value):
            if not variable.startswith("--pk-"):
                raise _s3("css_value_not_allowed", f"var({variable}) is not a pack variable: use var(--pk-...).",
                          property=name)
        if "attr(" in value.lower():
            raise _s3("css_value_not_allowed", "attr() is not allowed in a mock.", property=name)
        out.append([name, value])
    return out


def parse_css(css: str) -> list[dict]:
    """S1 then S3 for the model stylesheet; the rule list."""
    if not isinstance(css, str):
        raise _s3("not_text", "css must be a string.")
    css_s1(css)
    if "\\" in css:
        raise _s3("css_malformed", "CSS escapes (backslashes) are not allowed in a mock.")
    text, rules, index = _strip_comments(css), [], 0
    while index < len(text):
        if text[index].isspace():
            index += 1
            continue
        if text[index] == "@":
            name = re.match(r"@[-a-zA-Z]*", text[index:]).group(0)
            raise _s3("css_at_rule_not_allowed", f"{name} is not allowed in a mock stylesheet: the pack handles "
                      "fonts and width classes.", at_rule=name)
        opening = text.find("{", index)
        if opening < 0:
            raise _s3("css_malformed", f"A selector without a block: {text[index:index + 60].strip()!r}.")
        closing = text.find("}", opening)
        if closing < 0:
            raise _s3("css_malformed", "A block is not closed.")
        selector, block = " ".join(text[index:opening].split()), text[opening + 1:closing]
        if "{" in block:
            raise _s3("css_malformed", "Nested blocks are not allowed in a mock stylesheet.")
        if not selector or len(selector) > MAX_SELECTOR_CHARS or not _SELECTOR_RE.fullmatch(selector):
            raise _s3("css_selector_not_allowed", f"Not an allowed selector: {selector[:60]!r}.")
        rules.append({"selector": selector, "declarations": _declarations(block)})
        index = closing + 1
    return rules


# ── whole fragments ─────────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Fragment:
    tree: list
    rules: list = field(default_factory=list)

    def payload_part(self) -> dict:
        return {"tree": self.tree, "rules": self.rules}


def check_size(tree: list, rules: list) -> None:
    size = len(serialize_html(tree).encode("utf-8")) + len(serialize_css(rules).encode("utf-8"))
    if size > MAX_FRAGMENT_BYTES:
        raise _s3("oversized", f"The fragment is {size} bytes serialized; the limit is {MAX_FRAGMENT_BYTES}.",
                  limit_bytes=MAX_FRAGMENT_BYTES, bytes=size)


def parse_fragment(html: str, css: str, *, pack: str | None = None) -> Fragment:
    """Parse and check a whole fragment: S1 over the markup and the stylesheet first, then S3 (pack, size,
    shape, allowlists), then S2. Raises :class:`FragmentRefused`."""
    if not isinstance(html, str) or not isinstance(css, str):
        raise _s3("not_text", "fragment must be {\"html\": \"...\", \"css\": \"...\"} with two strings.")
    tokens = _tokens(html) if len(html.encode("utf-8")) <= _HARD_INPUT_BYTES else None
    if tokens is not None:
        _check_s1_tokens(tokens)
    css_s1(css)
    if pack is not None and pack not in PACKS:
        raise _s3("unknown_pack", f"Unknown pack {pack!r}: use one of {', '.join(PACKS)}.", pack=pack)
    size = len(html.encode("utf-8")) + len(css.encode("utf-8"))
    if tokens is None or size > MAX_FRAGMENT_BYTES:
        raise _s3("oversized", f"The fragment is {size} bytes; the limit is {MAX_FRAGMENT_BYTES}.",
                  limit_bytes=MAX_FRAGMENT_BYTES, bytes=size)
    tree = _build(tokens)
    rules = parse_css(css)
    check_tree(tree)
    if not any(is_element(node) for node in tree):
        raise _s3("empty", "The fragment has no element.")
    return Fragment(tree, rules)


# ── serialization ────────────────────────────────────────────────────────────────────────────

def _serialize(node: Any) -> str:
    if not is_element(node):
        return html_lib.escape(node, quote=False)
    attrs = "".join(f' {name}="{html_lib.escape(value, quote=True)}"' if value != "" else f" {name}"
                    for name, value in node["attrs"].items())
    if node["tag"] in VOID_ELEMENTS and node.get("ns") != "svg":
        return f"<{node['tag']}{attrs}>"
    return f"<{node['tag']}{attrs}>{''.join(_serialize(child) for child in node['children'])}</{node['tag']}>"


def serialize_html(tree: list) -> str:
    """The tree as HTML again (escaped text, quoted attributes): what an export and a size check read."""
    return "".join(_serialize(node) for node in tree)


def serialize_css(rules: list) -> str:
    return "".join(f"{rule['selector']} {{ " + "".join(f"{name}: {value}; " for name, value in rule["declarations"])
                   + "}\n" for rule in rules)


def fragment_hash(tree: list, rules: list) -> str:
    text = json.dumps({"tree": tree, "rules": rules}, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
