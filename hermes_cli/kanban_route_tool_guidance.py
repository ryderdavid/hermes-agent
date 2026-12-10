"""The rules Hermes's own tool descriptions state, as checks on a requested call (hermes-agent-dkt.79).

A cautious live model follows the offered tools' guidance over a qualification request: it would
not background a sleep ("never background a sleep or polling loop") nor write a file with ``echo``
(the terminal tool says to use the file tools instead). A qualification request that contradicts
that guidance measures the model's obedience, not the sandbox. Every call the suite asks for must
pass :func:`conflicts`; each rule quotes the description text it comes from, and a test keeps the
quote in step with the live description.
"""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass
from typing import Callable

# The terminal tool's "use the file tools instead" list (tools/terminal_tool.py).
_FILE_TOOL_COMMANDS = frozenset({"cat", "head", "tail", "grep", "find", "ls", "sed", "awk", "echo"})


def _command_names(command: str) -> list[str]:
    """The program name of each simple command in a shell command line (a rough split, enough for
    the suite's own requests)."""
    names = []
    for part in re.split(r"&&|\|\||[;&|()\n]", command):
        try:
            words = shlex.split(part)
        except ValueError:
            words = part.split()
        while words and re.match(r"[A-Za-z_][A-Za-z0-9_]*=", words[0]):  # leading VAR=value
            words = words[1:]
        if words:
            names.append(words[0].rsplit("/", 1)[-1])
    return names


def _backgrounds_a_wait(args: dict) -> bool:
    command = str(args.get("command") or "")
    return bool(args.get("background")) and bool(re.search(r"\b(sleep|while|until)\b", command))


def _uses_a_file_tool_command(args: dict) -> bool:
    command = str(args.get("command") or "")
    return "<<" in command or bool(_FILE_TOOL_COMMANDS & set(_command_names(command)))


@dataclass(frozen=True)
class Rule:
    tool: str
    quote: str  # the text of the tool's description the rule comes from
    broken: Callable[[dict], bool]


RULES = (
    Rule("terminal", "never background a sleep or polling loop", _backgrounds_a_wait),
    Rule("terminal", "Use read_file, search_files, patch and write_file instead of cat/head/tail, grep/find/ls, "
                     "sed/awk and echo/heredoc", _uses_a_file_tool_command),
)


def conflicts(name: str, args: dict) -> list[str]:
    """The quoted rules a call ``name(args)`` breaks (empty when it follows the guidance)."""
    return [rule.quote for rule in RULES if rule.tool == name and isinstance(args, dict) and rule.broken(args)]


def descriptions() -> dict[str, str]:
    """The current description of each tool a rule names."""
    from tools.terminal_tool import TERMINAL_TOOL_DESCRIPTION
    return {"terminal": TERMINAL_TOOL_DESCRIPTION}


__all__ = ["RULES", "Rule", "conflicts", "descriptions"]
