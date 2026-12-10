"""Which models the assist service may use: ``candidates`` for the settings page and the default picks.

Subscription routes the owner already pays for come first and are the only ones picked by default; a
metered or local model is used only when the owner names it (``assist.route.*`` or a pinned
``auxiliary.assist_judge`` / ``auxiliary.assist_write``). Antigravity is a chat's own ``agy`` session, not
a callable model (``agent/auxiliary_client.py`` refuses it for every auxiliary call and no turn route can
bind it), so it is never a candidate.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping, Optional

from . import settings

# In the order the settings page lists them. ``google-ai-ultra`` is listed once that provider exists.
SUBSCRIPTION_PROVIDERS = ("claude-subscription-directsdk-experimental", "openai-codex", "google-ai-ultra")
NOT_CALLABLE_PROVIDERS = frozenset({"antigravity"})
_PROVIDER_LABELS = {
    "claude-subscription-directsdk-experimental": "Claude subscription",
    "openai-codex": "ChatGPT",
    "google-ai-ultra": "Google AI Ultra",
}
_FAST_MARKS = ("haiku", "flash", "-mini", "-nano", "-lite", "spark", "instant")
_DEEP_MARKS = ("opus", "fable", "mythos", "-pro", "-max", "ultra", "thinking", "astra", "o1-", "o3-", "o4-")
_PER_PROVIDER_LIMIT = 12
_METERED_LIMIT = 3
_CACHE_SECONDS = 120.0
JUDGE_TASK, WRITE_TASK = "assist_judge", "assist_write"


def speed_of(model_id: str) -> str:
    """``fast`` | ``balanced`` | ``deep`` from the model id's family name."""
    name = str(model_id or "").lower()
    if any(mark in name for mark in _FAST_MARKS):
        return "fast"
    if any(mark in name for mark in _DEEP_MARKS):
        return "deep"
    return "balanced"


def model_label(provider: str, model_id: str, provider_name: str = "") -> str:
    """``Haiku 5.5 · Claude subscription``-style label: the id tidied, then where it runs."""
    base = str(model_id or "").split("/")[-1]
    for suffix in ("[1m]",):
        base = base.removesuffix(suffix)
    words = [w for w in base.replace("claude-", "").replace("_", "-").split("-") if w and not (w.isdigit() and len(w) == 8)]
    tidy, numbers = [], []
    for word in words:
        if word.replace(".", "").isdigit():
            numbers.append(word)
        else:
            if numbers:
                tidy.append(".".join(numbers))
                numbers = []
            tidy.append(word.upper() if word in ("gpt",) else word.capitalize())
    if numbers:
        tidy.append(".".join(numbers))
    where = _PROVIDER_LABELS.get(provider) or provider_name or provider
    return f"{' '.join(tidy) or model_id} · {where}"


def _candidate(provider: str, model_id: str, provider_name: str, subscription: bool) -> dict[str, Any]:
    return {"provider": provider, "id": model_id, "label": model_label(provider, model_id, provider_name),
            "subscription": subscription, "speed": speed_of(model_id), "available": True}


def build_candidates(rows: Iterable[Mapping[str, Any]], configured: Iterable[Optional[Mapping[str, str]]] = ()) -> list[dict[str, Any]]:
    """Candidates from provider rows (``slug``, ``name``, ``models``): subscription providers in their fixed
    order with their models, then every other provider with its few fastest models. A configured model
    that no row offers is appended as ``available: false`` so the settings page can still show it."""
    by_slug = {str(row.get("slug") or ""): row for row in rows if row.get("slug")}
    out: list[dict[str, Any]] = []
    for slug in SUBSCRIPTION_PROVIDERS:
        row = by_slug.get(slug)
        for model_id in list((row or {}).get("models") or [])[:_PER_PROVIDER_LIMIT]:
            out.append(_candidate(slug, str(model_id), str(row.get("name") or ""), True))
    for slug, row in by_slug.items():
        if slug in SUBSCRIPTION_PROVIDERS or slug in NOT_CALLABLE_PROVIDERS:
            continue
        models = [str(m) for m in (row.get("models") or [])]
        ranked = sorted(models, key=lambda m: ("fast", "balanced", "deep").index(speed_of(m)))
        for model_id in ranked[:_METERED_LIMIT]:
            out.append(_candidate(slug, model_id, str(row.get("name") or ""), False))
    seen = {(c["provider"], c["id"]) for c in out}
    for ref in configured:
        if ref and (ref["provider"], ref["id"]) not in seen and ref["provider"] not in NOT_CALLABLE_PROVIDERS:
            seen.add((ref["provider"], ref["id"]))
            out.append({**_candidate(ref["provider"], ref["id"], "", ref["provider"] in SUBSCRIPTION_PROVIDERS),
                        "label": ref.get("label") or model_label(ref["provider"], ref["id"]), "available": False})
    return out


def _ref(candidate: Mapping[str, Any]) -> dict[str, str]:
    return {"provider": candidate["provider"], "id": candidate["id"], "label": candidate["label"]}


def pick_quick(candidates: list[dict[str, Any]]) -> Optional[dict[str, str]]:
    """The gateway's own pick: the first fast subscription model, else the first balanced one. Never a
    metered or local model, and never a deep one."""
    usable = [c for c in candidates if c["subscription"] and c["available"]]
    for speed in ("fast", "balanced"):
        for candidate in usable:
            if candidate["speed"] == speed:
                return _ref(candidate)
    return None


def pick_writer(candidates: list[dict[str, Any]], quick: Optional[Mapping[str, str]],
                aux_default: Callable[[str], str]) -> Optional[dict[str, str]]:
    """Model for summaries and outlines: the quick provider's own auxiliary default when it is offered,
    else its first balanced model, else the quick model."""
    if quick is None:
        return None
    same = [c for c in candidates if c["provider"] == quick["provider"] and c["available"] and c["speed"] != "deep"]
    wanted = aux_default(quick["provider"])
    for candidate in same:
        if wanted and candidate["id"] == wanted:
            return _ref(candidate)
    for candidate in same:
        if candidate["speed"] == "balanced":
            return _ref(candidate)
    return dict(quick)


@dataclass(frozen=True)
class Routes:
    """Resolved model routes. A route is ``{provider, id, label}``; None means "let ``call_llm`` resolve
    the task" when ``*_pinned`` is true (the owner pinned ``auxiliary.<task>``), else "no model"."""

    quick: Optional[dict[str, str]]
    judge: Optional[dict[str, str]]
    write: Optional[dict[str, str]]
    judge_pinned: bool = False
    write_pinned: bool = False

    def can(self, task: str) -> bool:
        if task == JUDGE_TASK:
            return self.judge is not None or self.judge_pinned
        return self.write is not None or self.write_pinned


def task_pinned(cfg: Optional[Mapping[str, Any]], task: str) -> bool:
    """Whether the owner pinned ``auxiliary.<task>`` to a route (anything but the "auto" placeholder)."""
    aux = (cfg or {}).get("auxiliary") if isinstance(cfg, Mapping) else None
    block = aux.get(task) if isinstance(aux, Mapping) else None
    if not isinstance(block, Mapping):
        return False
    provider = str(block.get("provider") or "").strip().lower()
    return provider not in ("", "auto", "main") or bool(str(block.get("model") or "").strip()) or bool(
        str(block.get("base_url") or "").strip())


def resolve_routes(cfg: Optional[Mapping[str, Any]], candidates: list[dict[str, Any]],
                   aux_default: Callable[[str], str] = lambda provider: "") -> Routes:
    quick = settings.configured_model(cfg, "quick_model") or pick_quick(candidates)
    judge_pinned, write_pinned = task_pinned(cfg, JUDGE_TASK), task_pinned(cfg, WRITE_TASK)
    judge = settings.configured_model(cfg, "judge_model") or (None if judge_pinned else quick)
    write = None if write_pinned else pick_writer(candidates, quick, aux_default)
    return Routes(quick=quick, judge=judge, write=write, judge_pinned=judge_pinned, write_pinned=write_pinned)


# ── I/O: what this install can reach ──────────────────────────────────────────────────────────

_cache_lock = threading.Lock()
_cache: dict[str, tuple[float, list[dict[str, Any]]]] = {}


def provider_rows() -> list[dict[str, Any]]:
    """Providers with credentials on this install and their curated models. Catalogs come from the disk
    cache only (``non_blocking_catalogs``), so a slow provider never stalls a settings read."""
    from hermes_cli.config import load_config_readonly
    from hermes_cli.model_switch_providers import list_authenticated_providers
    cfg = load_config_readonly()
    model = cfg.get("model") if isinstance(cfg.get("model"), dict) else {}
    return list_authenticated_providers(
        current_provider=str(model.get("provider") or ""), current_base_url=str(model.get("base_url") or ""),
        current_model=str(model.get("default") or ""), user_providers=cfg.get("providers"),
        probe_custom_providers=False, non_blocking_catalogs=True, max_models=40)


def _aux_default(provider: str) -> str:
    from agent.auxiliary_client import _get_aux_model_for_provider
    try:
        return _get_aux_model_for_provider(provider) or ""
    except Exception:  # health: allow BLE001 -- a provider lookup failure only loses the preferred writer
        return ""


def available_candidates(cfg: Optional[Mapping[str, Any]], *, refresh: bool = False) -> list[dict[str, Any]]:
    """``build_candidates`` over this install's providers, cached per profile home for two minutes (the
    triage path must not list providers on every prompt)."""
    from hermes_constants import get_hermes_home
    home = str(get_hermes_home())
    configured = [settings.configured_model(cfg, key) for key in ("quick_model", "judge_model")]
    key = home + "|" + repr(configured)
    now = time.monotonic()
    with _cache_lock:
        hit = _cache.get(key)
        if hit and not refresh and now - hit[0] < _CACHE_SECONDS:
            return [dict(c) for c in hit[1]]
    try:
        rows = provider_rows()
    except Exception:  # health: allow BLE001 -- an unreadable provider inventory means "no candidates", never an RPC error
        import logging
        logging.getLogger(__name__).warning("assist: provider inventory unavailable", exc_info=True)
        rows = []
    built = build_candidates(rows, configured)
    with _cache_lock:
        _cache[key] = (now, built)
    return [dict(c) for c in built]


def current_routes(cfg: Optional[Mapping[str, Any]]) -> Routes:
    return resolve_routes(cfg, available_candidates(cfg), _aux_default)


def forget_cache() -> None:
    with _cache_lock:
        _cache.clear()
