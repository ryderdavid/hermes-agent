"""The worker route registry for epic runs (hermes-agent-dkt.27, task 6.1).

Design Decision 15 of ``beads-epic-runner`` ("Only qualified routes are offered", "Approved
routes only"). A **route** is a provider plus a model. A route is offered at kickoff, and admits
work, only when all of these hold:

1. **Approved.** Its provider has an entry in the allowlist, ``kanban.run_routes`` in config,
   with ``approved: true``. Only subscription routes and local models belong there. An entry
   names the route's ``lane`` (``host-tools`` or ``external-agent``), its ``adapter``, the
   ``endpoint`` the provider must resolve to, the ``credential_sources`` it may resolve from
   (``fnmatch`` patterns over the resolved runtime's ``source``), an optional ``api_mode`` and
   ``vendor_cli``, an optional ``context_length`` and ``max_iterations``, and ``plan_models``.
2. **Included in the plan.** The model is in the entry's ``plan_models``: the models the
   subscription covers without paid extra usage. That list is the definition of "included in
   the plan"; anything else is not offered.
3. **Qualified.** The route's current qualification record (the newest row in
   ``epic_run_route_qualifications`` for its provider, model and lane) passed, with the
   entry's adapter. The qualification suite (bead 6.2, ``hermes kanban qualify-route``)
   writes records through :func:`record_qualification`; no record means unqualified.
4. **Still the qualified versions.** The installed Hermes adapter version, and the vendor CLI
   version where the route invokes one (``claude``, ``agy``), equal the record's
   (:mod:`hermes_cli.kanban_route_versions`). A mismatch withdraws the route
   (``version_mismatch``) until it is requalified, and status says which version changed.

**Context window.** A route's ``context_length`` caps the window its worker's agent uses: the
Ollama ``num_ctx`` it requests, the LM Studio preload, and the compressor's budget
(:mod:`agent.route_context_cap`). ``model.context_length`` describes only the default model, so it
never reaches a route. A route on a local ``http(s)`` endpoint defaults to
:data:`DEFAULT_LOCAL_CONTEXT_LENGTH` when it sets none; otherwise a local server is asked for the
model's full window (262144 tokens for ``ornith:9b`` on Ollama, about 15 GB). A hosted route is
uncapped unless it sets one. Qualification runs under the same cap and records it, and a later
change of the cap withdraws the route (``version_mismatch``) until it is requalified
(hermes-agent-dkt.70). Ollama ignores ``num_ctx`` on its OpenAI-compatible endpoint, so an Ollama
route qualifies only when the server loads the model at the cap on its own
(:mod:`hermes_cli.kanban_route_ollama_cap`).

**Model calls.** A route's ``max_iterations`` caps the model calls one attempt of its worker makes,
over ``kanban.run_worker.max_iterations`` (:func:`hermes_cli.kanban_budget.run_worker_max_iterations`,
hermes-agent-dkt.76). It does not withdraw the route.

The resolved endpoint and credential source are checked before admitting work
(:func:`check_runtime`, used by :mod:`hermes_cli.kanban_epic_run_routes`), since they depend on
the live sign-in, not on config alone.

Example::

    kanban:
      run_routes:
        codex:
          provider: openai-codex
          lane: host-tools
          adapter: codex_responses
          api_mode: codex_responses
          approved: true
          endpoint: https://chatgpt.com/backend-api/codex
          credential_sources: [hermes-auth-store, credential_pool]
          plan_models: [gpt-6.2-sol]
"""

from __future__ import annotations

import fnmatch
import json
import sqlite3
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping, Optional

LANES = ("host-tools", "external-agent")
CONFIG_KEY = "run_routes"

# Why a route is not offered.
NOT_APPROVED = "not_approved"
NOT_IN_PLAN = "not_in_plan"
NOT_QUALIFIED = "not_qualified"
VERSION_MISMATCH = "version_mismatch"
INVALID_CONFIG = "invalid_config"

QUALIFICATION_RESULTS = ("passed", "failed")

# The window a local route's worker uses when its entry sets no ``context_length``. Hermes refuses
# anything under ``agent.model_metadata.MINIMUM_CONTEXT_LENGTH`` (64000) for tool use, and the
# 6.7 local routes were qualified at 65536 (LM Studio loaded with ``-c 65536``), so this is the
# smallest power-of-two window that clears the floor and matches what was qualified.
DEFAULT_LOCAL_CONTEXT_LENGTH = 65536
MINIMUM_ROUTE_CONTEXT_LENGTH = 64000  # agent.model_metadata.MINIMUM_CONTEXT_LENGTH


@dataclass(frozen=True)
class RouteSpec:
    """One allowlist entry: an approved provider and the models its plan includes."""

    name: str
    provider: str
    lane: str
    adapter: str
    approved: bool
    endpoint: str
    credential_sources: tuple[str, ...]
    plan_models: tuple[str, ...]
    api_mode: Optional[str] = None
    vendor_cli: Optional[str] = None
    context_length: Optional[int] = None  # as configured; see effective_context_length()
    max_iterations: Optional[int] = None  # model calls per attempt; None = kanban.run_worker's cap

    def effective_context_length(self) -> Optional[int]:
        """The window this route's worker runs with: its ``context_length``, else
        :data:`DEFAULT_LOCAL_CONTEXT_LENGTH` for a local ``http(s)`` endpoint, else None
        (uncapped)."""
        if self.context_length is not None:
            return self.context_length
        return DEFAULT_LOCAL_CONTEXT_LENGTH if _is_local_http(self.endpoint) else None


def _is_local_http(endpoint: str) -> bool:
    # ``is_local_endpoint`` counts any dotless host as local, which would include a plugin's
    # ``process://<name>`` endpoint; only an HTTP server can be asked for a window.
    if not endpoint.lower().startswith(("http://", "https://")):
        return False
    from agent.model_metadata import is_local_endpoint
    return is_local_endpoint(endpoint)


@dataclass(frozen=True)
class RouteStatus:
    provider: str
    model: str
    offered: bool
    reason: Optional[str] = None
    detail: str = ""
    spec: Optional[RouteSpec] = None
    qualification: Optional[dict] = None

    def as_dict(self) -> dict:
        out: dict[str, Any] = {"provider": self.provider, "model": self.model}
        if self.spec is not None:
            out.update(route=self.spec.name, lane=self.spec.lane, adapter=self.spec.adapter)
        if not self.offered:
            out.update(reason=self.reason, detail=self.detail)
        return out


class RouteConfigError(ValueError):
    pass


# --------------------------------------------------------------------------
# The allowlist (config)
# --------------------------------------------------------------------------

def _str(entry: Mapping, key: str, name: str, *, required: bool = True) -> Optional[str]:
    value = entry.get(key)
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise RouteConfigError(f"run route {name!r} needs {key}")
        return None
    if not isinstance(value, str):
        raise RouteConfigError(f"run route {name!r}: {key} must be a string")
    return value.strip()


def _strs(entry: Mapping, key: str, name: str) -> tuple[str, ...]:
    value = entry.get(key) or []
    if isinstance(value, str) or not isinstance(value, Iterable):
        raise RouteConfigError(f"run route {name!r}: {key} must be a list")
    out = tuple(str(v).strip() for v in value if str(v).strip())
    if not out:
        raise RouteConfigError(f"run route {name!r} needs at least one entry in {key}")
    return out


def _context_length(entry: Mapping, name: str) -> Optional[int]:
    value = entry.get("context_length")
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < MINIMUM_ROUTE_CONTEXT_LENGTH:
        raise RouteConfigError(f"run route {name!r}: context_length must be a whole number of tokens, "
                               f"at least {MINIMUM_ROUTE_CONTEXT_LENGTH} (e.g. 65536, not '64K')")
    return value


def _max_iterations(entry: Mapping, name: str) -> Optional[int]:
    value = entry.get("max_iterations")
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise RouteConfigError(f"run route {name!r}: max_iterations must be a whole number of model calls, at least 1")
    return value


def parse_route(name: str, entry: Any) -> RouteSpec:
    if not isinstance(entry, Mapping):
        raise RouteConfigError(f"run route {name!r} must be a mapping")
    lane = _str(entry, "lane", name)
    if lane not in LANES:
        raise RouteConfigError(f"run route {name!r}: lane must be one of {', '.join(LANES)}")
    approved = entry.get("approved", False)
    if not isinstance(approved, bool):
        raise RouteConfigError(f"run route {name!r}: approved must be true or false")
    return RouteSpec(
        name=name, provider=_str(entry, "provider", name), lane=lane,
        adapter=_str(entry, "adapter", name), approved=approved,
        endpoint=_str(entry, "endpoint", name).rstrip("/"),
        credential_sources=_strs(entry, "credential_sources", name),
        plan_models=_strs(entry, "plan_models", name),
        api_mode=_str(entry, "api_mode", name, required=False),
        vendor_cli=_str(entry, "vendor_cli", name, required=False),
        context_length=_context_length(entry, name),
        max_iterations=_max_iterations(entry, name),
    )


def parse_allowlist(kanban_config: Optional[Mapping]) -> tuple[list[RouteSpec], dict[str, str]]:
    """``(specs, errors)`` from ``kanban.run_routes``. A malformed entry is never approved; its
    error is kept (keyed by its provider when it names one) so status can say why."""
    raw = (kanban_config or {}).get(CONFIG_KEY) if isinstance(kanban_config, Mapping) else None
    specs: list[RouteSpec] = []
    errors: dict[str, str] = {}
    if not isinstance(raw, Mapping):
        return specs, errors
    for name in sorted(raw):
        try:
            specs.append(parse_route(str(name), raw[name]))
        except RouteConfigError as exc:
            entry = raw[name]
            provider = entry.get("provider") if isinstance(entry, Mapping) else None
            errors[str(provider or name)] = str(exc)
    # A route is a provider plus a model, so a provider has one entry; two make both invalid.
    providers = [s.provider for s in specs]
    for provider in sorted({p for p in providers if providers.count(p) > 1}):
        errors[provider] = f"provider {provider} has more than one run route entry"
    specs = [s for s in specs if s.provider not in errors]
    return specs, errors


def _kanban_config() -> Mapping:
    from hermes_cli.config import load_config_readonly
    from hermes_cli.config_backend import ConfigBackendUnavailable
    try:
        kanban = (load_config_readonly() or {}).get("kanban")
    except ConfigBackendUnavailable:
        return {}
    return kanban if isinstance(kanban, Mapping) else {}


# --------------------------------------------------------------------------
# Qualification records (written by bead 6.2's suite)
# --------------------------------------------------------------------------

def record_qualification(
    conn: sqlite3.Connection, *, provider: str, model: str, lane: str, adapter: str,
    adapter_version: str, vendor_cli: Optional[str] = None, vendor_cli_version: Optional[str] = None,
    passed: bool, evidence: Optional[str] = None,
) -> int:
    """Append a qualification record for one route; it becomes the route's current record."""
    from hermes_cli.kanban_db_connect import write_txn
    if lane not in LANES:
        raise ValueError(f"lane must be one of {', '.join(LANES)}")
    for what, value in (("provider", provider), ("model", model), ("adapter", adapter),
                        ("adapter_version", adapter_version)):
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{what} must be a non-empty string")
    if vendor_cli and not (vendor_cli_version or "").strip():
        raise ValueError("a record naming a vendor CLI needs its version")
    with write_txn(conn, allow_nested=True):
        cur = conn.execute(
            "INSERT INTO epic_run_route_qualifications (provider, model, lane, adapter, adapter_version, "
            "vendor_cli, vendor_cli_version, result, evidence, recorded_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (provider.strip(), model.strip(), lane, adapter.strip(), adapter_version.strip(),
             vendor_cli or None, vendor_cli_version or None, "passed" if passed else "failed",
             evidence, int(time.time())),
        )
    return int(cur.lastrowid)


def current_qualification(conn: Optional[sqlite3.Connection], provider: str, model: str,
                          lane: str) -> Optional[dict]:
    """The route's newest qualification record, or None (no record, or no table yet)."""
    if conn is None:
        return None
    try:
        row = conn.execute(
            "SELECT * FROM epic_run_route_qualifications WHERE provider = ? AND model = ? AND lane = ? "
            "ORDER BY id DESC LIMIT 1", (provider, model, lane),
        ).fetchone()
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):
            return None
        raise
    if row is None:
        return None
    keys = ("id", "provider", "model", "lane", "adapter", "adapter_version", "vendor_cli",
            "vendor_cli_version", "result", "recorded_at")
    return {**{k: row[k] for k in keys}, "context_length": _recorded_context_length(row["evidence"])}


def _recorded_context_length(evidence: Optional[str]) -> Optional[int]:
    """The context cap the qualification ran under, from its evidence (None: uncapped, or a record
    from before caps were recorded)."""
    try:
        value = json.loads(evidence or "{}").get("context_length")
    except (TypeError, ValueError, AttributeError):
        return None
    return value if isinstance(value, int) and not isinstance(value, bool) else None


# --------------------------------------------------------------------------
# The catalog: which routes are offered, and why the others are not
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class RouteCatalog:
    specs: tuple[RouteSpec, ...] = ()
    errors: Mapping[str, str] = field(default_factory=dict)
    qualifications: Mapping[tuple[str, str, str], dict] = field(default_factory=dict)
    # provider -> what is installed now (InstalledVersions); a provider missing here is not
    # version-checked (a catalog built without probing).
    installed: Mapping[str, Any] = field(default_factory=dict)

    def spec_for(self, provider: str) -> Optional[RouteSpec]:
        return next((s for s in self.specs if s.provider == provider), None)

    def status(self, provider: str, model: str) -> RouteStatus:
        spec = self.spec_for(provider)
        if spec is None:
            if provider in self.errors:
                return RouteStatus(provider, model, False, INVALID_CONFIG,
                                   f"its allowlist entry is invalid: {self.errors[provider]}")
            return RouteStatus(provider, model, False, NOT_APPROVED,
                               f"provider {provider} is not on the approved-route allowlist "
                               f"(kanban.{CONFIG_KEY})")
        if not spec.approved:
            return RouteStatus(provider, model, False, NOT_APPROVED,
                               f"route {spec.name} is on the allowlist but not approved", spec)
        if model not in spec.plan_models:
            return RouteStatus(provider, model, False, NOT_IN_PLAN,
                               f"model {model} is not included in route {spec.name}'s plan "
                               f"({', '.join(spec.plan_models)})", spec)
        record = self.qualifications.get((provider, model, spec.lane))
        if record is None:
            return RouteStatus(provider, model, False, NOT_QUALIFIED,
                               f"it is not qualified: no qualification record for the {spec.lane} lane", spec)
        if record["result"] != "passed":
            return RouteStatus(provider, model, False, NOT_QUALIFIED,
                               f"it is not qualified: its last {spec.lane} qualification failed", spec, record)
        if record["adapter"] != spec.adapter:
            return RouteStatus(provider, model, False, NOT_QUALIFIED,
                               f"it is not qualified: it was qualified with adapter {record['adapter']}, "
                               f"and the allowlist names {spec.adapter}", spec, record)
        mismatch = version_mismatch(spec, record, self.installed.get(provider)) or context_mismatch(spec, record)
        if mismatch:
            return RouteStatus(provider, model, False, VERSION_MISMATCH,
                               f"it is withdrawn until requalified: {mismatch} "
                               f"(requalify with `hermes kanban qualify-route {spec.name} --model {model}`)",
                               spec, record)
        return RouteStatus(provider, model, True, spec=spec, qualification=record)

    def routes(self) -> list[RouteStatus]:
        """Every route the allowlist names (each entry's provider with each plan model)."""
        out = [self.status(s.provider, m) for s in self.specs for m in s.plan_models]
        out += [self.status(p, "*") for p in sorted(self.errors)]
        return sorted(out, key=lambda r: (r.provider, r.model))

    def offers(self, requested: Iterable[Mapping] = ()) -> dict:
        """What a proposal shows: offered routes, and every other configured or requested route
        with the reason it is not offered. Sorted, so the proposal digest is stable."""
        statuses = {(r.provider, r.model): r for r in self.routes()}
        for route in requested:
            key = (route["provider"], route["model"])
            statuses.setdefault(key, self.status(*key))
        ordered = [statuses[k] for k in sorted(statuses)]
        return {"offered": [r.as_dict() for r in ordered if r.offered],
                "not_offered": [r.as_dict() for r in ordered if not r.offered]}


def version_mismatch(spec: RouteSpec, record: Mapping, installed: Any) -> Optional[str]:
    """Why the installed adapter or vendor CLI is not the one ``record`` qualified, or None.
    ``installed`` is an :class:`~hermes_cli.kanban_route_versions.InstalledVersions` (None: not
    checked)."""
    if installed is None:
        return None
    if record.get("adapter_version") != installed.adapter_version:
        return (f"it was qualified with adapter version {record.get('adapter_version')}, "
                f"and {installed.adapter_version} is installed")
    if spec.vendor_cli:
        if record.get("vendor_cli") != spec.vendor_cli:
            return (f"its record names vendor CLI {record.get('vendor_cli') or '(none)'}, "
                    f"and the allowlist names {spec.vendor_cli}")
        if installed.vendor_cli_version is None:
            return (f"{spec.vendor_cli} is not installed or does not report a version "
                    f"(qualified with {record.get('vendor_cli_version')})")
        if record.get("vendor_cli_version") != installed.vendor_cli_version:
            return (f"it was qualified with {spec.vendor_cli} {record.get('vendor_cli_version')}, "
                    f"and {spec.vendor_cli} {installed.vendor_cli_version} is installed")
    return None


def context_mismatch(spec: RouteSpec, record: Mapping) -> Optional[str]:
    """Why the route's context cap is not the one ``record`` was qualified under, or None
    (hermes-agent-dkt.70). A different cap is a different load of the model, so it needs its own
    qualification."""
    qualified, now = record.get("context_length"), spec.effective_context_length()
    if qualified == now:
        return None
    def show(value: Optional[int]) -> str:
        return str(value) if value else "no cap"
    return f"it was qualified with context_length {show(qualified)}, and the allowlist now gives {show(now)}"


def _installed(spec: RouteSpec) -> Any:
    from hermes_cli import kanban_route_versions as versions
    try:
        return versions.installed_versions(spec.adapter, spec.vendor_cli)
    except Exception as exc:  # versions that cannot be read never match a record
        return versions.InstalledVersions(f"(could not be read: {exc})", spec.vendor_cli, None)


def load_catalog(conn: Optional[sqlite3.Connection], kanban_config: Optional[Mapping] = None) -> RouteCatalog:
    """The allowlist from ``kanban_config`` (default: the live ``kanban`` config) with each
    route's current qualification record from ``conn`` (None: no records, nothing qualified),
    and the installed versions of every route that has a record."""
    if kanban_config is None:
        kanban_config = _kanban_config()
    specs, errors = parse_allowlist(kanban_config)
    quals = {}
    installed = {}
    for spec in specs:
        for model in spec.plan_models:
            record = current_qualification(conn, spec.provider, model, spec.lane)
            if record is not None:
                quals[(spec.provider, model, spec.lane)] = record
                if spec.provider not in installed:
                    installed[spec.provider] = _installed(spec)
    return RouteCatalog(tuple(specs), dict(errors), quals, installed)


# --------------------------------------------------------------------------
# Endpoint and credential source (checked before admitting work)
# --------------------------------------------------------------------------

RuntimeResolver = Callable[[str, str], Mapping[str, Any]]


def _resolve_runtime(provider: str, model: str) -> Mapping[str, Any]:
    """Resolve the route the way a worker would; only endpoint, source and api_mode are kept."""
    from agent.gemini_route import route_use
    from hermes_cli.runtime_provider import deferred_token_mint, resolve_runtime_provider
    with deferred_token_mint(), route_use("delegation"):  # a worker is a delegated task (GR13a)
        runtime = resolve_runtime_provider(requested=provider, target_model=model)
    return {"base_url": runtime.get("base_url"), "source": runtime.get("source"),
            "api_mode": runtime.get("api_mode"), "provider": runtime.get("provider")}


_RESOLVER: RuntimeResolver = _resolve_runtime


def _resolve_credentials(provider: str, model: str) -> Mapping[str, Any]:
    """The credential a worker on the route gets, resolved as live chat resolves it: the entry the
    provider's credential pool selects now (an exhausted entry is skipped, then priority decides)
    and the pool itself, so a rejected key can rotate to the next entry; or the resolved key when
    the provider has no pool (hermes-agent-dkt.77)."""
    from agent.gemini_route import route_use
    from hermes_cli.runtime_provider import resolve_runtime_provider
    with route_use("delegation"):
        runtime = resolve_runtime_provider(requested=provider, target_model=model)
    return {"api_key": runtime.get("api_key"), "credential_pool": runtime.get("credential_pool")}


_CREDENTIALS: RuntimeResolver = _resolve_credentials


def set_runtime_resolver(resolver: Optional[RuntimeResolver],
                         credentials: Optional[RuntimeResolver] = None) -> None:
    """Replace how routes are resolved (tests; None restores the real resolvers). A replaced
    ``resolver`` also gives the route's credentials unless ``credentials`` is passed."""
    global _RESOLVER, _CREDENTIALS
    _RESOLVER = resolver or _resolve_runtime
    _CREDENTIALS = credentials or resolver or _resolve_credentials


def route_credentials(spec: RouteSpec, model: str) -> dict:
    """``{"api_key", "credential_pool"}`` a worker on ``spec``/``model`` would use (see
    :func:`_resolve_credentials`)."""
    resolved = _CREDENTIALS(spec.provider, model) or {}
    return {"api_key": resolved.get("api_key"), "credential_pool": resolved.get("credential_pool")}


#: How the external-agent lane resolves, by adapter. Its vendor agent is not a Hermes provider (the
#: provider resolver has never heard of ``antigravity-acp``): it runs as ``agy acp`` in the sealed
#: private home and signs in there (hermes-agent-0ee.9).
EXTERNAL_AGENT_RUNTIME: dict[str, dict[str, str]] = {
    "antigravity_acp": {"base_url": "acp://agy", "source": "agy"},
}


def _external_agent_runtime(spec: RouteSpec) -> Mapping[str, Any]:
    runtime = EXTERNAL_AGENT_RUNTIME.get(spec.adapter)
    if runtime is None:
        raise ValueError(f"the external-agent lane has no runtime for adapter {spec.adapter}")
    from agent.transports.antigravity_acp_seal import available
    why = available()
    if why:
        raise RuntimeError(why)
    return dict(runtime)


def check_runtime(spec: RouteSpec, model: str) -> Optional[str]:
    """None when the route resolves to its approved endpoint from an approved credential source
    (and api_mode, when the entry names one); otherwise why not. An external-agent route resolves
    from its adapter (:data:`EXTERNAL_AGENT_RUNTIME`) unless a test replaced the resolver."""
    try:
        if spec.lane == "external-agent" and _RESOLVER is _resolve_runtime:
            runtime = _external_agent_runtime(spec)
        else:
            runtime = _RESOLVER(spec.provider, model) or {}
    except Exception as exc:  # an unresolvable route admits nothing
        return f"route {spec.name} ({spec.provider}/{model}) does not resolve: {exc}"
    endpoint = str(runtime.get("base_url") or "").rstrip("/")
    if endpoint != spec.endpoint:
        return (f"route {spec.name} resolves to endpoint {endpoint or '(none)'}, "
                f"not the approved {spec.endpoint}")
    source = str(runtime.get("source") or "")
    if not any(fnmatch.fnmatchcase(source, pattern) for pattern in spec.credential_sources):
        return (f"route {spec.name} resolves its credential from {source or '(unknown)'}, "
                f"which is not an approved source ({', '.join(spec.credential_sources)})")
    if spec.api_mode and runtime.get("api_mode") != spec.api_mode:
        return (f"route {spec.name} resolves to api_mode {runtime.get('api_mode')}, "
                f"not the approved {spec.api_mode}")
    return None


def route_context(kanban_config: Optional[Mapping], provider: Optional[str],
                  model: Optional[str]) -> Optional[dict]:
    """The context cap a worker on ``provider``/``model`` runs with, as ``{"endpoint", "model",
    "context_length"}`` for :func:`agent.route_context_cap.bind_route_context`, or None (no route
    entry for the provider, or an uncapped route)."""
    if not provider or not model:
        return None
    specs, _errors = parse_allowlist(kanban_config)
    spec = next((s for s in specs if s.provider == provider), None)
    cap = spec.effective_context_length() if spec is not None else None
    if cap is None:
        return None
    return {"endpoint": spec.endpoint, "model": model, "context_length": cap}


def route_max_iterations(kanban_config: Optional[Mapping], provider: Optional[str]) -> Optional[int]:
    """The ``max_iterations`` the run route for ``provider`` sets, or None (no valid entry, or it
    sets none; :func:`hermes_cli.kanban_budget.run_worker_max_iterations` then falls back)."""
    if not provider:
        return None
    specs, _errors = parse_allowlist(kanban_config)
    spec = next((s for s in specs if s.provider == provider), None)
    return spec.max_iterations if spec is not None else None


__all__ = [
    "DEFAULT_LOCAL_CONTEXT_LENGTH",
    "INVALID_CONFIG",
    "LANES",
    "NOT_APPROVED",
    "NOT_IN_PLAN",
    "NOT_QUALIFIED",
    "VERSION_MISMATCH",
    "RouteCatalog",
    "RouteConfigError",
    "RouteSpec",
    "RouteStatus",
    "check_runtime",
    "context_mismatch",
    "current_qualification",
    "load_catalog",
    "parse_allowlist",
    "parse_route",
    "record_qualification",
    "route_context",
    "route_credentials",
    "route_max_iterations",
    "set_runtime_resolver",
    "version_mismatch",
]
