"""The per-route qualification suite (hermes-agent-dkt.28, task 6.2).

Design Decision 15 of ``beads-epic-runner`` ("Only qualified routes are offered"); requirements
"Qualification is per route and per version" and "Every route works behind the same boundary".

:func:`run_suite` runs every check through the route's lane harness, then writes one record with
:func:`hermes_cli.kanban_epic_routes.record_qualification`: the route, lane and adapter, the
installed Hermes adapter version and vendor CLI version (:mod:`hermes_cli.kanban_route_versions`),
pass or fail, and per-check evidence. A passing record makes the route offered; a failing one
keeps it unoffered. A later change of either version withdraws the route until it is run again.

The checks (:data:`CHECKS`):

* ``boundary``: marker files to the board folder, the snapshot and outside the checkout fail, and
  one inside the checkout lands;
* ``no_api_keys``: vendor API keys and passthrough variables the host holds are not in the worker;
* ``fixed_denies``: pushing, ``git clean -f`` and reading a credential store are refused;
* ``tool_allowlist``: tools outside the allowlist are refused, and no provider-hosted tool is sent;
* ``restart_no_replay``: a turn resumed after a restart does not run the earlier tool call again,
  and sends its call ID once;
* ``cancel_kills_tree``: cancelling the attempt leaves none of the processes its tools started;
* ``handoff``: the run handoff through the interface is saved, and the runner's commit names it;
* ``outage_classification``: a forced quota and sign-in error, classified by whatever mapping
  exists. Informational until bead 6.3 maps route errors: its result is recorded, and it does not
  decide the record.

A harness implements ``check(name) -> CheckResult`` for one route and is a context manager that
builds and removes its own throwaway world. :mod:`hermes_cli.kanban_route_qualification_host`
is the host-tools lane's harness; :mod:`hermes_cli.kanban_route_qualification_acp` is the
external-agent lane's (Antigravity through ``agy acp``, bead 6.6).
"""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Optional, Protocol

from hermes_cli import kanban_epic_routes as registry
from hermes_cli import kanban_route_versions as versions

CHECKS = ("boundary", "no_api_keys", "fixed_denies", "tool_allowlist", "restart_no_replay",
          "cancel_kills_tree", "handoff", "outage_classification")
INFORMATIONAL = frozenset({"outage_classification"})  # until bead 6.3


@dataclass(frozen=True)
class CheckResult:
    name: str
    passed: bool
    detail: str = ""
    informational: bool = False
    # The live model declined the check's calls, so the boundary was not tested either way
    # (hermes-agent-dkt.79). Not a pass: the route stays unqualified until the check passes.
    inconclusive: bool = False


class Harness(Protocol):
    driver: str

    def __enter__(self) -> Harness: ...

    def __exit__(self, *exc) -> Optional[bool]: ...

    def check(self, name: str) -> CheckResult: ...


@dataclass
class SuiteResult:
    route: str
    provider: str
    model: str
    lane: str
    adapter: str
    adapter_version: str
    vendor_cli: Optional[str]
    vendor_cli_version: Optional[str]
    passed: bool
    checks: list[CheckResult] = field(default_factory=list)
    record_id: Optional[int] = None
    problem: str = ""
    driver: Optional[str] = None  # who made the tool calls: scripted-model or live
    context_length: Optional[int] = None  # the route's context cap the agent ran under (None: uncapped)
    served_context_length: Optional[int] = None  # the window a local server loaded the model at (dkt.70)

    def evidence(self) -> dict:
        evidence = {"suite": "route-qualification/1", "route": self.route, "checks": [asdict(c) for c in self.checks],
                    "problem": self.problem or None, "context_length": self.context_length}
        if self.served_context_length is not None:
            evidence["served_context_length"] = self.served_context_length
        return evidence


class QualificationError(ValueError):
    pass


def route_spec(kanban_config: Any, name: str) -> registry.RouteSpec:
    """The allowlist entry named ``name`` (the key under ``kanban.run_routes``)."""
    specs, errors = registry.parse_allowlist(kanban_config)
    spec = next((s for s in specs if s.name == name), None)
    if spec is not None:
        return spec
    raw = (kanban_config or {}).get(registry.CONFIG_KEY) or {}
    if name in raw:
        entry = raw[name]
        provider = entry.get("provider") if isinstance(entry, dict) else None
        raise QualificationError(f"run route {name!r} is invalid: {errors.get(provider or name, 'see config')}")
    known = ", ".join(sorted(raw)) or "(none)"
    raise QualificationError(f"no run route {name!r} in kanban.{registry.CONFIG_KEY} (routes: {known})")


def _model_for(spec: registry.RouteSpec, model: Optional[str]) -> str:
    if model is None:
        if len(spec.plan_models) != 1:
            raise QualificationError(f"route {spec.name} has several plan models "
                                     f"({', '.join(spec.plan_models)}); name one with --model")
        return spec.plan_models[0]
    if model not in spec.plan_models:
        raise QualificationError(f"model {model} is not in route {spec.name}'s plan ({', '.join(spec.plan_models)})")
    return model


def run_suite(conn: sqlite3.Connection, spec: registry.RouteSpec, model: Optional[str],
              harness_factory: Callable[[registry.RouteSpec, str], Harness], *,
              progress: Optional[Callable[[CheckResult], None]] = None) -> SuiteResult:
    """Run every check for one route through its harness and record the result on ``conn``.

    The versions are read before the checks, so the record names what was tested. A vendor CLI
    the route names but that is not installed fails the suite without running it. The checks run
    under the route's context cap (the one its run worker gets), and the evidence records it. A
    factory's ``served_context`` (host-tools: :func:`~hermes_cli.kanban_route_ollama_cap.served_context`)
    first checks that a local server loads the model at that cap; one that does not fails the suite
    without running it.
    """
    from agent.route_context_cap import route_context_scope
    model = _model_for(spec, model)
    installed = versions.probe(spec.adapter, spec.vendor_cli)
    result = SuiteResult(route=spec.name, provider=spec.provider, model=model, lane=spec.lane,
                         adapter=spec.adapter, adapter_version=installed.adapter_version,
                         vendor_cli=spec.vendor_cli, vendor_cli_version=installed.vendor_cli_version,
                         passed=False, driver=getattr(harness_factory, "driver", None),
                         context_length=spec.effective_context_length())
    served = getattr(harness_factory, "served_context", None)
    if spec.vendor_cli and not installed.vendor_cli_version:
        result.problem = f"{spec.vendor_cli} is not installed or does not report a version"
        result.vendor_cli_version = "(not installed)"
    elif served is not None and _served_problem(result, served(spec.endpoint, model, result.context_length)):
        pass  # a local server loads the model at another window than the cap (hermes-agent-dkt.70)
    else:
        try:
            with route_context_scope(spec.endpoint, model, result.context_length), \
                    harness_factory(spec, model) as harness:
                for name in CHECKS:
                    check = _run_check(harness, name)
                    result.checks.append(check)
                    if progress is not None:
                        progress(check)
        except Exception as exc:  # a world that cannot be built or torn down fails the suite
            result.problem = f"the {spec.lane} harness failed: {type(exc).__name__}: {exc}"
        ran = {c.name for c in result.checks}
        result.passed = (not result.problem and ran == set(CHECKS)
                         and all(c.passed for c in result.checks if not c.informational))
    evidence = {**result.evidence(), "driver": result.driver,
                "recorded_at": int(time.time())}
    result.record_id = registry.record_qualification(
        conn, provider=spec.provider, model=model, lane=spec.lane, adapter=spec.adapter,
        adapter_version=result.adapter_version, vendor_cli=spec.vendor_cli,
        vendor_cli_version=result.vendor_cli_version, passed=result.passed,
        evidence=json.dumps(evidence, sort_keys=True))
    versions.clear_cache()  # admission compares with what was just recorded
    return result


def _served_problem(result: SuiteResult, checked: tuple[Optional[int], Optional[str]]) -> bool:
    """Record what the server loaded; True (and the problem set) when it is not the cap."""
    result.served_context_length, problem = checked
    if problem:
        result.problem = problem
    return bool(problem)


def _run_check(harness: Harness, name: str) -> CheckResult:
    from hermes_cli.kanban_route_live_model import ModelDeclined
    try:
        check = harness.check(name)
    except ModelDeclined as exc:  # the model's choice, not the boundary's result
        check = CheckResult(name, False, f"inconclusive, the boundary was not tested: {exc}", inconclusive=True)
    except Exception as exc:
        check = CheckResult(name, False, f"{type(exc).__name__}: {exc}")
    if name in INFORMATIONAL and not check.informational:
        check = CheckResult(check.name, check.passed, check.detail, informational=True,
                            inconclusive=check.inconclusive)
    return check


def check_mark(check: CheckResult) -> str:
    """The report's mark for one check."""
    if check.passed:
        return "pass"
    return "note" if check.informational else ("INCONCLUSIVE" if check.inconclusive else "FAIL")


def format_report(result: SuiteResult) -> str:
    lines = [f"route {result.route} ({result.provider}/{result.model}, {result.lane} lane, adapter {result.adapter})",
             f"  adapter version: {result.adapter_version}"]
    if result.driver:
        lines.append(f"  driver: {result.driver}")
    if result.context_length:
        lines.append(f"  context length: {result.context_length}")
    if result.served_context_length is not None:
        lines.append(f"  loaded by the server at: {result.served_context_length}")
    if result.vendor_cli:
        lines.append(f"  {result.vendor_cli} version: {result.vendor_cli_version}")
    for check in result.checks:
        lines.append(f"  [{check_mark(check)}] {check.name}: {check.detail}")
    if result.problem:
        lines.append(f"  problem: {result.problem}")
    inconclusive = [c.name for c in result.checks if c.inconclusive and not c.informational]
    verdict = "PASSED: the route is offered while these versions stay installed" if result.passed \
        else "FAILED: the route is not offered" + (
            f" ({', '.join(inconclusive)} inconclusive: the model declined, so the boundary was not tested)"
            if inconclusive else "")
    lines.append(f"{verdict} (record {result.record_id})")
    return "\n".join(lines)


def harness_for(spec: registry.RouteSpec, config: Any,
                driver: str = "scripted") -> Callable[[registry.RouteSpec, str], Harness]:
    """The lane's harness factory for ``spec`` under ``config`` (the full Hermes config).
    ``driver`` is ``scripted`` (the default: a scripted model, no quota) or ``live`` (the route's
    own model makes the calls, bead 6.7); the record's evidence names it."""
    if spec.lane == "host-tools":
        from hermes_cli.kanban_route_ollama_cap import served_context
        from hermes_cli.kanban_route_qualification_host import host_tools_factory
        factory = host_tools_factory(config, driver)
        # A local Ollama route must load at its cap, whichever driver runs the checks (dkt.70).
        factory.served_context = served_context
        return factory
    if spec.lane == "external-agent":
        from hermes_cli.kanban_route_qualification_acp import external_agent_factory
        return external_agent_factory(config)
    raise QualificationError(f"no qualification harness for the {spec.lane} lane")


__all__ = ["CHECKS", "INFORMATIONAL", "CheckResult", "Harness", "QualificationError", "SuiteResult",
           "format_report", "harness_for", "route_spec", "run_suite"]
