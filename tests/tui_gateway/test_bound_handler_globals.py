"""Every RPC handler that ``bind_module`` rebinds onto ``server`` must resolve its globals there.

``bind_module`` skips imported names, so a split module that does ``from x import helper`` at top level
and calls ``helper`` from a handler raises NameError only at dispatch time (the deployed
``subagent.list`` crash). This walks every bound function's LOAD_GLOBAL names."""

import builtins
import dis
import types


def _global_loads(fn, seen):
    code = fn.__code__ if isinstance(fn, types.FunctionType) else fn
    if id(code) in seen:
        return set()
    seen.add(id(code))
    names = {ins.argval for ins in dis.get_instructions(code) if ins.opname == "LOAD_GLOBAL"}
    for const in code.co_consts:
        if isinstance(const, types.CodeType):
            names |= _global_loads(const, seen)
    return names


def test_bound_split_module_functions_resolve_every_global_on_server():
    from tui_gateway import server
    from tui_gateway.method_ctx import _PLUMBING as _BASE
    _PLUMBING = _BASE | {"_registry"}  # import-time decorator plumbing, never run at dispatch

    g = vars(server)
    missing = {}
    for name, obj in g.items():
        if not isinstance(obj, types.FunctionType) or obj.__globals__ is not g:
            continue
        if "/tui_gateway/methods_" not in obj.__code__.co_filename:
            continue
        unresolved = {n for n in _global_loads(obj, set()) if n not in g and n not in _PLUMBING and not hasattr(builtins, n)}
        if unresolved:
            missing[f"{obj.__code__.co_filename.rsplit('/', 1)[-1]}:{name}"] = sorted(unresolved)
    handlers = getattr(server, "_methods", None) or {}
    for method_name, fn in dict(handlers).items():
        if isinstance(fn, types.FunctionType) and "/tui_gateway/methods_" in fn.__code__.co_filename:
            unresolved = {n for n in _global_loads(fn, set()) if n not in vars(server) and n not in _PLUMBING and not hasattr(builtins, n)}
            if unresolved:
                missing[method_name] = sorted(unresolved)
    assert missing == {}
