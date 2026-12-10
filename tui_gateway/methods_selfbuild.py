"""Self-build RPC: ``selfbuild.list|get|start|answer|abandon|retry|promote|rollback|log`` (contracts in
``contracts/selfbuild.py``, protocol in ``docs/self-build-protocol.md``). Thin: every method calls
``gateway.selfbuild.service``. These are the owner's controls and are reachable only here, never as
model tools.

Bodies are rebound onto server.py's globals (method_ctx.bind_module) and reference them bare.
"""

from __future__ import annotations

from .method_ctx import HandlerRegistry, bind_module

_registry = HandlerRegistry()
method = _registry.method
_profile_scoped = _registry.profile_scoped

# Unknown run id (protocol §4) / a request the service refuses / an internal failure.
_E_SELFBUILD_UNKNOWN, _E_SELFBUILD_REFUSED, _E_SELFBUILD = -32004, 5081, 5080


def _selfbuild_answer(rid, call):
    """Run *call* against this profile's service and map its refusals to the wire."""
    from gateway.selfbuild.chat import service_for
    from gateway.selfbuild.service import SelfBuildError
    from gateway.selfbuild.store import UnknownRun
    try:
        return _ok(rid, call(service_for()))
    except UnknownRun:
        return _err(rid, _E_SELFBUILD_UNKNOWN, "unknown self-build run")
    except SelfBuildError as refusal:
        return _err(rid, _E_SELFBUILD_REFUSED, str(refusal))
    except Exception:
        logger.warning("selfbuild RPC failed", exc_info=True)
        return _err(rid, _E_SELFBUILD, "The self-build request failed")


def _selfbuild_run_method(name: str):
    """A method that takes ``{id}`` and answers ``{run}`` from the service method *name*."""
    def handler(rid, params: dict) -> dict:
        return _selfbuild_answer(rid, lambda service: {"run": getattr(service, name)(str(params.get("id") or ""))})
    return handler


@method("selfbuild.list")
@_profile_scoped
def _(rid, params: dict) -> dict:
    return _selfbuild_answer(rid, lambda service: service.list(
        params.get("limit") or 50, params.get("include_closed", True) is not False))


@method("selfbuild.get")
@_profile_scoped
def _(rid, params: dict) -> dict:
    return _selfbuild_run_method("get")(rid, params)


@method("selfbuild.start")
@_profile_scoped
def _(rid, params: dict) -> dict:
    return _selfbuild_answer(rid, lambda service: {"run": service.start(
        str(params.get("text") or ""), session_id=params.get("session_id") or None,
        target=params.get("target") or None)})


@method("selfbuild.answer")
@_profile_scoped
def _(rid, params: dict) -> dict:
    return _selfbuild_answer(rid, lambda service: {"run": service.answer(
        str(params.get("id") or ""), option_id=params.get("option_id"), text=params.get("text"))})


@method("selfbuild.abandon")
@_profile_scoped
def _(rid, params: dict) -> dict:
    return _selfbuild_run_method("abandon")(rid, params)


@method("selfbuild.retry")
@_profile_scoped
def _(rid, params: dict) -> dict:
    return _selfbuild_run_method("retry")(rid, params)


@method("selfbuild.promote")
@_profile_scoped
def _(rid, params: dict) -> dict:
    return _selfbuild_run_method("promote")(rid, params)


@method("selfbuild.rollback")
@_profile_scoped
def _(rid, params: dict) -> dict:
    return _selfbuild_answer(rid, lambda service: service.rollback(
        str(params.get("target") or ""), str(params.get("channel") or "")))


@method("selfbuild.log")
@_profile_scoped
def _(rid, params: dict) -> dict:
    return _selfbuild_answer(rid, lambda service: {"text": service.log(
        str(params.get("id") or ""), params.get("tail") or 200)})


def register(server) -> None:
    bind_module(globals(), server, skip=("_",))
    server._LONG_HANDLERS |= _registry.names()
