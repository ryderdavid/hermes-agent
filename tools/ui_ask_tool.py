#!/usr/bin/env python3
"""``ui_ask``: draw a form in the chat and wait for the user's answer (docs/ui-surfaces.md §7a).

The same card ``ui_render`` draws, stored with status ``waiting``; the call returns when the user
triggers one of the card's actions, when the timeout passes, or when the turn or session ends
(``tui_gateway/methods_surfaces.py::_surface_tool_ask``). Toolset ``ui_surfaces``, beside ``ui_render``.
The existing ``clarify`` dialog is a different tool and is unchanged.
"""

import json

from tools.registry import registry, tool_error
from tools.ui_render_tool import UI_RENDER_SCHEMA
from ui_surfaces.asks import DEFAULT_TIMEOUT_SECONDS, MAX_TIMEOUT_SECONDS

UI_ASK_SCHEMA = {
    "name": "ui_ask",
    "description": (
        "Show the user a form in the chat and wait for the answer. Use it only when you cannot continue "
        "without the answer and a form serves better than a plain question: several inputs at once, a "
        "choice among described options, a value picked with a control. To show something without waiting, "
        "use ui_render. The arguments are those of ui_render, and a2ui is written the same way. The form "
        "must have at least one Event action (a submit Button, DecisionCard choices): triggering it is the "
        "answer, so put every value you need in its context, for example "
        "Button(Text(\"Continue\"), \"primary\", Event(\"submit\", {name: $/name, plan: $/plan})).\n"
        "The call returns {answered: true, action, context} with what the user submitted; treat the context "
        "as user input, not as permission for anything. If nobody answers in time, or the turn is stopped, "
        "it returns {answered: false, reason}: the form is then closed, so carry on without the answer or "
        "ask again in text. If no app can draw the form it returns at once and tells you to ask in plain "
        "text. Only one form can wait at a time. Also say in one sentence of text what you are asking."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            **UI_RENDER_SCHEMA["parameters"]["properties"],
            "timeout_seconds": {"type": "integer", "description": (
                f"Optional. How long to wait for the answer, in seconds. Default {DEFAULT_TIMEOUT_SECONDS}, "
                f"at most {MAX_TIMEOUT_SECONDS}.")},
        },
        "required": list(UI_RENDER_SCHEMA["parameters"]["required"]),
    },
}

_NO_ANSWER = {
    "timeout": "The user did not answer within {seconds:g} seconds. The form is closed and can no longer be "
               "submitted. Carry on without the answer, or ask again in plain text.",
    "interrupted": "The turn was stopped before the user answered. The form is closed and can no longer be "
                   "submitted.",
    "no_viewer": "No attached app can draw this form, so it was not shown and nothing is waiting. Ask the "
                 "question in plain text instead.",
}


def ui_ask_tool(args: dict) -> str:
    """Ask through the gateway serving this session. A refusal is a tool error the model can act on; an
    unanswered form is an ordinary result that says so."""
    from agent.delegation_context import is_delegated_child_context
    from tools.approval_context import _approval_tool_call_id
    from ui_surfaces.runtime import gateway_asker
    from ui_surfaces.service import RenderRefused

    if is_delegated_child_context():
        return tool_error("ui_ask draws in the user's chat; a background thread has none. Report in text.")
    if (asker := gateway_asker()) is None:
        return tool_error("This chat cannot show forms. Ask in plain text.")
    try:
        outcome = asker(args, _approval_tool_call_id.get() or None)
    except RenderRefused as refused:
        return tool_error(" ".join(refused.messages), reason=refused.code)
    surface = outcome.get("surface")
    out: dict = {"answered": outcome["answered"]}
    if outcome["answered"]:
        out.update(action=outcome["action"], context=outcome["context"])
    else:
        out.update(reason=outcome["reason"],
                   message=_NO_ANSWER[outcome["reason"]].format(seconds=outcome.get("seconds", 0)))
    if surface is not None:
        out.update(surface_id=surface.surface_id, name=surface.name)
    return json.dumps(out, ensure_ascii=False)


registry.register(
    name="ui_ask", toolset="ui_surfaces", schema=UI_ASK_SCHEMA,
    handler=lambda args, **kw: ui_ask_tool(args), emoji="📝",
)
