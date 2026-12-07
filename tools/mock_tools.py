#!/usr/bin/env python3
"""``mock_render`` and ``mock_edit``: software screen mocks as scriptless fragments (docs/ui-surfaces.md, part
"Mock"; openspec mock-studio).

The model writes one small HTML/CSS/SVG fragment with a ``data-mid`` on every element and names a bundled
token pack; the gateway sanitizes it into a node tree, lints it for generic output and stores it. Edits are
``data-mid`` patches against ``base_revision``. Toolset ``ui_mock`` is folded in per session, only where an
attached client draws renderer ``mock`` and the turn's model may draw surfaces (``tui_gateway/methods_mock.py``).
Neither tool has a waiver field: only the owner waives a lint rule, from the Studio.
"""

import json

from tools.registry import registry, tool_error

_PACKS = "android-m3e, ios-26, macos-26 or web-saas"

MOCK_RENDER_SCHEMA = {
    "name": "mock_render",
    "description": (
        "Mock a screen of software the user is designing, as one scriptless HTML/CSS/SVG fragment styled by a "
        f"bundled platform pack ({_PACKS}). Use it for app or web screens the user plans to build; a briefing, "
        "deck or document is never a mock. Revise an existing mock with mock_edit, never by rendering again.\n"
        "Rules (a call that breaks one is refused and nothing is stored):\n"
        "- No script of any kind: no <script>, no on* attributes, no style or id attributes, no frames, forms or "
        "links to other files. URLs only as #fragment or data:image/...; CSS has no url() but data:image, no "
        "@import, @font-face or @media, and uses only var(--pk-...) variables.\n"
        "- Every element carries a unique data-mid: a lowercase letter, then lowercase letters, digits, _ or -.\n"
        "- Declare every state in the one fragment with data-state=\"populated\", \"loading\", \"empty\" and "
        "\"error\"; elements without data-state (title bar, navigation) show in every state.\n"
        "- Use the pack's classes for anything platform-specific: <nav class=\"pk-nav\"> for primary navigation "
        "(never position it), pk-row, pk-button, pk-chip, pk-metric (with data-window, data-threshold or "
        "data-action), pk-chrome, pk-fab, and icons as <i class=\"pk-icon\" data-icon=\"name\">.\n"
        "- The 13 lint rules refuse generic output: no emoji icons, vanity metrics, placeholder data (lorem, "
        "Acme, John Doe, Task 1), gradients, \"Dashboard\" or \"Welcome back\" titles, touch targets below the "
        "pack floor, a second accent hue, centered body paragraphs; and they want evidence: one visible string "
        "over 60 characters, one element with data-optional and no text, and a time (21:16) in the error state. "
        "Every failing rule comes back at once.\n"
        "Limits: 64 KiB, 400 elements, depth 32, 2,000 characters per text node."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": (
                "Short identifier of the mock in this chat: a lowercase letter, then lowercase letters, digits, _ "
                "or -, at most 48 characters (for example threads-screen).")},
            "title": {"type": "string", "description": "Shown above the mock."},
            "fallback_text": {"type": "string", "description": (
                "Plain text that says what the mock shows, for a client that cannot draw it.")},
            "pack": {"type": "string", "enum": ["android-m3e", "ios-26", "macos-26", "web-saas"],
                     "description": "The platform pack the mock targets first."},
            "targets": {"type": "array", "items": {"type": "string"}, "description": (
                "Optional: the platforms this work targets, when the user said so. Leave out to use the "
                "project's platforms; never add one the user or the project did not name.")},
            "fragment": {"type": "object", "description": "The fragment: {\"html\": \"...\", \"css\": \"...\"}.",
                         "properties": {"html": {"type": "string"}, "css": {"type": "string"}},
                         "required": ["html"]},
        },
        "required": ["name", "title", "fallback_text", "pack", "fragment"],
    },
}

MOCK_EDIT_SCHEMA = {
    "name": "mock_edit",
    "description": (
        "Change a mock with data-mid operations, applied all or nothing on top of base_revision (the revision "
        "your last mock result gave). A stale base_revision is refused with the current revision and what "
        "changed. Inserted markup follows the mock_render rules and the result is linted again.\n"
        "ops is a list:\n"
        '  {"op":"replace_text","mid":"row_2_title","value":"New text"}   (the element\'s own text)\n'
        '  {"op":"set_attr","mid":"filter_waiting","name":"aria-pressed","value":"true"}\n'
        '  {"op":"remove_attr","mid":"tokens_hour","name":"data-window"}\n'
        '  {"op":"replace_subtree","mid":"error_body","html":"<p data-mid=\\"error_body\\">...</p>"}\n'
        '  {"op":"insert_subtree","parent_mid":"thread_list","index":0,"html":"<li ...>...</li>"}   '
        "(or before_mid instead of index; index counts element children)\n"
        '  {"op":"remove","mid":"row_5"}\n'
        '  {"op":"move","mid":"row_4","parent_mid":"thread_list","index":1}   (index counted without the moved '
        "element)\n"
        '  {"op":"set_css","css":"..."}   (replaces the whole stylesheet)\n'
        "resolves closes the user's numbered comments: list each comment you acted on or answered as "
        '{"n":2,"reply":"one line, at most 200 characters"}, and leave the rest open. ops may be empty when '
        "resolves is set; that makes no new revision. export true writes the mock as one standalone HTML file "
        "and returns its media line: only when the user asks for the mock as a file."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "The mock's name (or give surface_id)."},
            "surface_id": {"type": "string", "description": "The mock's surface id, instead of name."},
            "base_revision": {"type": "integer", "description": "The revision your operations are based on."},
            "ops": {"type": "array", "items": {"type": "object"}, "description": "The operations, in order."},
            "resolves": {"type": "array", "items": {"type": "object"}, "description": (
                "Comments you closed: [{\"n\": <number>, \"reply\": \"<one line>\"}].")},
            "title": {"type": "string", "description": "Optional new title."},
            "fallback_text": {"type": "string", "description": "Optional new fallback text."},
            "export": {"type": "boolean", "description": "Write the standalone HTML export (only on request)."},
        },
        "required": ["ops"],
    },
}


def _call(tool: str, args: dict) -> str:
    from agent.delegation_context import is_delegated_child_context
    from tools.approval_context import _approval_tool_call_id
    from ui_surfaces.mock_service import MockRefused
    from ui_surfaces.runtime import mock_tool

    if is_delegated_child_context():
        return tool_error("A background thread cannot draw a mock. Describe the screen in text.")
    if (handler := mock_tool(tool)) is None:
        return tool_error("This chat cannot show a mock. Describe the screen in text.")
    try:
        result = handler(args if isinstance(args, dict) else {}, _approval_tool_call_id.get() or None)
    except MockRefused as refused:
        return tool_error(refused.message, reason=refused.code, **refused.data)
    return json.dumps(result, ensure_ascii=False)


registry.register(name="mock_render", toolset="ui_mock", schema=MOCK_RENDER_SCHEMA,
                  handler=lambda args, **kw: _call("mock_render", args), emoji="📱")
registry.register(name="mock_edit", toolset="ui_mock", schema=MOCK_EDIT_SCHEMA,
                  handler=lambda args, **kw: _call("mock_edit", args), emoji="📱")
