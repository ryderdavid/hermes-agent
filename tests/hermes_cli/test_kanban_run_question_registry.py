"""Every question kind the run raises has an answer consumer or is marked non-blocking
(hermes-agent-dkt.58).

An answered question with no consumer used to apply nothing: the run stayed held for ever. This
test reads the source of every ``record_question`` call, works out the kind (the key's leading
``<kind>:``) and checks that the installed run phases register a consumer for it
(``kanban_epic_run_chat.register_answer_consumer``) or mark it non-blocking
(``register_non_blocking``). A new kind without either fails here. So does a call whose key this
test cannot read: build the key from a literal or a module constant so it can.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

from gateway import epic_run_executor as executor
from hermes_cli import kanban_epic_run_chat as chat
from hermes_cli import kanban_epic_runs as runs
from hermes_cli import kanban_run_delivery as rd
from hermes_cli import kanban_run_integrate as ri
from hermes_cli import kanban_run_phases as phases

ROOT = Path(__file__).resolve().parents[2]
SOURCES = ("hermes_cli", "gateway", "tools", "plugins", "agent")

# The kinds the run raises today: a reviewed list, so a change to it is a visible decision.
EXPECTED_KINDS = {
    "block_loop:", "closed_elsewhere:", "delivery_blocked:", "discovery:", "elapsed_cap:",
    "final_check_failed:", "integrate_blocked:", "integrated_before_drop:", "integration_held:", "observation:",
    "provider_outage:",
    "requirement_add:", "route_change:", "verify_blocked:", "verify_elsewhere_failed:",
}

_DICTS = (runs._PHASES, runs._PHASE_STATUSES, runs._PHASE_ORDER, runs._ACTION_RULES, chat._CONSUMERS,
          chat._NON_BLOCKING, rd._DELIVERED_HOOKS, ri._INTEGRATED_HOOKS, executor.DEFAULT_REGISTRY._handlers,
          executor.DEFAULT_OBSERVERS._handlers, executor.DEFAULT_OBSERVE_TARGETS._targets)


@pytest.fixture
def installed():
    saved = [dict(registry) for registry in _DICTS]
    for registry in _DICTS:
        registry.clear()
    phases.install_run_phases()
    try:
        yield
    finally:
        for registry, before in zip(_DICTS, saved):
            registry.clear()
            registry.update(before)


# --------------------------------------------------------------------------
# Reading the kinds out of the source
# --------------------------------------------------------------------------

class Unresolved(Exception):
    pass


class _Module:
    def __init__(self, path: str, source: str):
        self.path = path
        self.tree = ast.parse(source)
        self.parent: dict[ast.AST, ast.AST] = {}
        for node in ast.walk(self.tree):
            for child in ast.iter_child_nodes(node):
                self.parent[child] = node
        self.constants = {t.id: n.value.value for n in self.tree.body if isinstance(n, ast.Assign)
                          and isinstance(n.value, ast.Constant) and isinstance(n.value.value, str)
                          for t in n.targets if isinstance(t, ast.Name)}

    def scope(self, node: ast.AST):
        while node in self.parent:
            node = self.parent[node]
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                return node
        return self.tree

    def calls_to(self, name: str):
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Call) and _name(node.func) == name:
                yield node


def _name(func: ast.AST) -> str:
    return func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""


def _leads(mod: _Module, node: ast.AST, depth: int = 0) -> set[str]:
    """The literal text each value of ``node`` can start with."""
    if depth > 8:
        raise Unresolved("too deep")
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {node.value}
    if isinstance(node, ast.JoinedStr):
        text = ""
        for part in node.values:
            if isinstance(part, ast.Constant):
                text += str(part.value)
            elif isinstance(part.value, ast.Name) and part.value.id in mod.constants:
                text += mod.constants[part.value.id]
            else:
                break
        return {text}
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _leads(mod, node.left, depth + 1)
    if isinstance(node, ast.Call) and _name(node.func) == "ask_key" and node.args:
        return _leads(mod, node.args[0], depth + 1)
    if isinstance(node, ast.Name):
        if node.id in mod.constants:
            return {mod.constants[node.id]}
        scope = mod.scope(node)
        assigned = [n.value for n in ast.walk(scope) if isinstance(n, ast.Assign)
                    and any(isinstance(t, ast.Name) and t.id == node.id for t in n.targets)]
        if assigned:
            return set().union(*(_leads(mod, value, depth + 1) for value in assigned))
        if isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)):
            params = [a.arg for a in (*scope.args.posonlyargs, *scope.args.args)]
            if node.id in params:
                index, found = params.index(node.id), set()
                for call in mod.calls_to(scope.name):
                    if len(call.args) > index:
                        found |= _leads(mod, call.args[index], depth + 1)
                    found |= set().union(*(_leads(mod, k.value, depth + 1) for k in call.keywords
                                           if k.arg == node.id))
                if found:
                    return found
    raise Unresolved(ast.unparse(node))


def _kind(text: str, where: str) -> str:
    if ":" not in text:
        raise Unresolved(f"{where}: the key's leading literal {text!r} names no '<kind>:'")
    return text[: text.index(":") + 1]


def kinds_in(path: str, source: str) -> dict[str, list[str]]:
    """``{kind: [where it is raised]}`` for every ``record_question`` call in ``source``."""
    mod, out = _Module(path, source), {}
    for call in mod.calls_to("record_question"):
        where = f"{path}:{call.lineno}"
        keys = [k.value for k in call.keywords if k.arg == "question_key"]
        if len(call.args) > 2:
            keys.append(call.args[2])
        if any(k.arg is None for k in call.keywords):  # record_question(conn, **question)
            keys.extend(v for d in ast.walk(mod.tree) if isinstance(d, ast.Dict)
                        for k, v in zip(d.keys, d.values)
                        if isinstance(k, ast.Constant) and k.value == "question_key")
        if not keys:
            raise Unresolved(f"{where}: no question key")
        for key in keys:
            try:
                leads = _leads(mod, key)
            except Unresolved as exc:
                raise Unresolved(f"{where}: cannot read the key {exc}") from None
            for text in leads:
                out.setdefault(_kind(text, where), []).append(where)
    return out


def raised_kinds() -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for top in SOURCES:
        for path in sorted((ROOT / top).rglob("*.py")):
            source = path.read_text(encoding="utf-8")
            if "record_question" not in source or path.name == "kanban_epic_runs.py":
                continue
            for kind, where in kinds_in(str(path.relative_to(ROOT)), source).items():
                out.setdefault(kind, []).extend(where)
    return out


def unhandled(kinds) -> list[str]:
    return sorted(k for k in kinds if chat.answer_handling(f"{k}x") is None)


# --------------------------------------------------------------------------
# The registry
# --------------------------------------------------------------------------

def test_every_question_kind_raised_in_the_code_has_a_consumer_or_is_non_blocking(installed):
    kinds = raised_kinds()
    assert set(kinds) == EXPECTED_KINDS, (
        "the question kinds raised changed; review each new one's answer handling and update EXPECTED_KINDS")
    assert unhandled(kinds) == [], {k: kinds[k] for k in unhandled(kinds)}


def test_every_registered_kind_is_one_the_run_raises(installed):
    registered = set(chat._CONSUMERS) | set(chat._NON_BLOCKING)
    assert registered == EXPECTED_KINDS
    assert not set(chat._CONSUMERS) & set(chat._NON_BLOCKING)  # a kind is one or the other


def test_non_blocking_kinds_name_what_reads_their_answer(installed):
    # A new obligation's answer is applied (hermes-agent-dkt.45): it proposes a change or files a follow-up.
    assert set(chat._NON_BLOCKING) == {"observation:"}
    assert all(why.strip() for why in chat._NON_BLOCKING.values())


def test_a_new_kind_without_a_consumer_fails_the_registry(installed):
    source = (
        'NEW_PREFIX = "brand_new:"\n'
        "def ask(ctx, thing):\n"
        "    runs.record_question(ctx.conn, ctx.run_id, f\"{NEW_PREFIX}{thing}\", 'body')\n"
        "def ask_later(conn, run_id, key):\n"
        "    record_question(conn, run_id, key, 'body')\n"
        "def caller(conn, run_id):\n"
        "    ask_later(conn, run_id, 'another_new:' + run_id)\n"
    )
    kinds = kinds_in("synthetic.py", source)
    assert set(kinds) == {"brand_new:", "another_new:"}
    assert unhandled(kinds) == ["another_new:", "brand_new:"]


def test_a_key_the_registry_cannot_read_fails_it():
    source = "def ask(ctx, key_from_somewhere_else):\n    record_question(ctx.conn, ctx.run_id, make_key(), 'b')\n"
    with pytest.raises(Unresolved):
        kinds_in("synthetic.py", source)


def test_only_record_question_writes_a_question():
    """A question written by any other path would escape the registry."""
    writers = []
    for top in SOURCES:
        for path in (ROOT / top).rglob("*.py"):
            text = path.read_text(encoding="utf-8")
            if "INTO epic_run_questions" in text:
                writers.append(path.name)
    assert writers == ["kanban_epic_runs.py"]
