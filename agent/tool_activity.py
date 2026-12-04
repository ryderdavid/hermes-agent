"""Purpose-first display metadata for tool activity rows: ``purpose`` + ``action_category``.

Display only. Nothing here changes tool execution, results or receipts, and nothing here is ever
fed back into a model's context. Known tools get a deterministic label (same value live and on
reopen, since history recomputes it from the stored call). Ambiguous multipurpose calls (a shell
command, a code cell) may be refined off the main path by a bounded, batched fast-model call
(``auxiliary.activity_summary``) that sees only a redacted, truncated view of the one call; the
accepted result is persisted by conversation + tool call id so a reopened chat replays it without
recomputation. Any failure leaves the deterministic fallback in place.
"""

from __future__ import annotations

import contextvars
import json
import logging
import os
import re
import threading
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

ACTION_CATEGORIES = frozenset({
    "read_skill", "inspect_image", "search", "file_bug", "command", "read", "edit", "web", "browser", "code",
    "other",
})
# The aux task (config.yaml ``auxiliary.activity_summary``) shared by tool-purpose enrichment and the
# background-review lesson.
AUX_TASK = "activity_summary"
# Where an accepted enrichment is stored on the tool-result row (``display_metadata``).
METADATA_KEY = "tool_activity"

_PURPOSE_MAX_CHARS = 72
_INPUT_MAX_CHARS = 240
_BATCH_MAX = 8
_BATCH_WINDOW_S = 0.25
_MAX_TOKENS = 400


def _basename(value: Any) -> str:
    text = str(value or "").strip().rstrip("/")
    return os.path.basename(text)[:60] if text else ""


def _named(template: str, fallback: str, value: str) -> str:
    return template.format(value) if value else fallback


def _skill_name(args: dict) -> str:
    return str(args.get("name") or "").strip()[:60]


# tool name -> (category, purpose(args) or None). Purposes describe the attempt ("Filing …", never
# "Filed …"): the row's authoritative status says whether it worked.
_FIXED: dict[str, tuple[str, Optional[Callable[[dict], str]]]] = {
    "skill_view": ("read_skill", lambda a: _named("Reading the {} skill", "Reading a saved skill", _skill_name(a))),
    "skills_list": ("read_skill", lambda a: "Browsing saved skills"),
    "vision_analyze": ("inspect_image", lambda a: "Inspecting an image"),
    "web_search": ("search", lambda a: "Searching the web"),
    "session_search": ("search", lambda a: "Searching past conversations"),
    "search_files": ("search", lambda a: "Searching files"),
    "read_file": ("read", lambda a: _named("Reading {}", "Reading a file", _basename(a.get("path")))),
    "write_file": ("edit", lambda a: _named("Writing {}", "Writing a file", _basename(a.get("path")))),
    "patch": ("edit", lambda a: _named("Editing {}", "Editing a file", _basename(a.get("path")))),
    "web_extract": ("web", lambda a: "Reading a web page"),
    "skill_manage": ("edit", lambda a: _named("Updating the {} skill", "Updating a saved skill", _skill_name(a))),
    "memory": ("edit", lambda a: "Updating memory"),
    "todo": ("other", lambda a: "Updating the task list"),
    "terminal": ("command", None),
    "execute_code": ("code", None),
}
_ENRICHABLE = frozenset({"terminal", "execute_code"})

# Shell segments, read deterministically. Filing outranks lookup so a "search, else create" chain is
# labelled by its write; the row status still reports whether anything was created.
_FILE_ISSUE_RE = re.compile(r"^(?:gh\s+issue\s+create|bd\s+(?:create|new)|glab\s+issue\s+create|jira\s+issue\s+create)\b")
_LOOKUP_ISSUE_RE = re.compile(
    r"^(?:gh\s+issue\s+(?:list|search)|gh\s+search\s+issues|bd\s+(?:list|search|ready)|glab\s+issue\s+list)\b")
_VIEW_ISSUE_RE = re.compile(r"^(?:gh\s+issue\s+view|bd\s+show)\b")
_SEARCH_RE = re.compile(r"^(?:rg|grep|egrep|fgrep|find|fd|ag)\b")
_READ_RE = re.compile(r"^(?:cat|head|tail|less|bat|wc)\b")
_SEGMENT_SPLIT_RE = re.compile(r"\s*(?:&&|\|\||;|\|)\s*")
_ENV_PREFIX_RE = re.compile(r"^(?:[A-Za-z_][A-Za-z0-9_]*=\S*\s+)+")

_COMMAND_RULES: tuple[tuple[re.Pattern, str, str], ...] = (
    (_FILE_ISSUE_RE, "file_bug", "Filing an issue"),
    (_LOOKUP_ISSUE_RE, "search", "Checking for an existing issue"),
    (_VIEW_ISSUE_RE, "read", "Reading an issue"),
    (_SEARCH_RE, "search", "Searching files"),
    (_READ_RE, "read", "Reading a file"),
)


def _command_segments(command: str) -> list[str]:
    return [_ENV_PREFIX_RE.sub("", seg.strip()) for seg in _SEGMENT_SPLIT_RE.split(command or "") if seg.strip()]


def _classify_command(command: str) -> Optional[dict[str, str]]:
    segments = [seg for seg in _command_segments(command) if not seg.startswith("cd ")]
    for pattern, category, purpose in _COMMAND_RULES:
        if any(pattern.match(seg) for seg in segments):
            return {"purpose": purpose, "action_category": category}
    return None


def activity_fields(name: str, args: Any) -> dict[str, str]:
    """The deterministic label, plus its finished form (``purpose_done``) when there is one."""
    from agent.tool_purpose_tense import with_done
    return with_done(_activity_fields(name, args))


def _activity_fields(name: str, args: Any) -> dict[str, str]:
    """Deterministic ``{purpose?, action_category?}`` for one call; ``{}`` for an unknown tool (the
    client keeps its own fallback). Pure: the history projection recomputes the same value."""
    args = args if isinstance(args, dict) else {}
    name = str(name or "")
    if name.startswith("browser_"):
        return {"action_category": "browser", "purpose": "Using the browser"}
    fixed = _FIXED.get(name)
    if fixed is None:
        return {}
    category, purpose_of = fixed
    if name == "terminal" and (known := _classify_command(str(args.get("command") or ""))):
        return known
    fields = {"action_category": category}
    if purpose_of is not None:
        fields["purpose"] = purpose_of(args)
    return fields


def needs_enrichment(name: str, args: Any) -> bool:
    """A multipurpose call whose deterministic label carries no purpose."""
    return str(name or "") in _ENRICHABLE and "purpose" not in activity_fields(name, args)


def stored_activity(display_metadata: Any) -> dict[str, str]:
    """The accepted enrichment a tool row carries, validated again on read."""
    stored = display_metadata.get(METADATA_KEY) if isinstance(display_metadata, dict) else None
    if not isinstance(stored, dict):
        return {}
    purpose = clean_purpose(stored.get("purpose"))
    category = stored.get("action_category")
    out: dict[str, str] = {}
    if purpose:
        out["purpose"] = purpose
    if category in ACTION_CATEGORIES:
        out["action_category"] = category
    return out


def projected_activity(name: str, args: Any, display_metadata: Any = None) -> dict[str, str]:
    """What live and history both ship: the persisted enrichment over the deterministic label."""
    from agent.tool_purpose_tense import with_done
    return with_done({**_activity_fields(name, args), **stored_activity(display_metadata)})


# ── validation ──────────────────────────────────────────────────────────────────────────────


def _redacted(text: str) -> str:
    from agent.redact import redact_for_egress
    return redact_for_egress(text)


def clean_purpose(value: Any) -> str:
    """A short single-line attempt phrase ("Checking …"), or "" when the text is unusable: wrong type,
    multi-line, too long, a URL, an outcome claim, or anything the redactor would change."""
    if not isinstance(value, str):
        return ""
    text = value.strip().rstrip(".").strip()
    if not text or "\n" in text or len(text) > _PURPOSE_MAX_CHARS or "://" in text or "`" in text:
        return ""
    first = text.split(" ", 1)[0]
    if not (first.isalpha() and first.lower().endswith("ing") and len(first) > 4):
        return ""
    if _redacted(text) != text:
        return ""
    return text[0].upper() + text[1:]


def validate_enrichment(item: Any, fallback_category: str) -> dict[str, str]:
    """Accept a model item's purpose; an absent/invalid category keeps the deterministic one."""
    if not isinstance(item, dict):
        return {}
    purpose = clean_purpose(item.get("purpose"))
    if not purpose:
        return {}
    category = item.get("action_category")
    return {"purpose": purpose, "action_category": category if category in ACTION_CATEGORIES else fallback_category}


# ── fast route ───────────────────────────────────────────────────────────────────────────────


def _task_config() -> dict[str, Any]:
    from agent.auxiliary_task_config import _get_auxiliary_task_config
    return _get_auxiliary_task_config(AUX_TASK) or {}


def main_runtime_from_agent(agent: Any) -> Optional[dict[str, Any]]:
    if agent is None:
        return None
    runtime: dict[str, Any] = {}
    for field in ("provider", "model", "base_url", "api_key", "api_mode", "auth_mode", "session_id"):
        value = getattr(agent, field, None)
        if isinstance(value, str) and value.strip():
            runtime[field] = value.strip()
        elif field == "api_key" and callable(value):
            runtime[field] = value
    return runtime or None


def fast_route_available(main_runtime: Optional[dict[str, Any]]) -> bool:
    """Enrichment runs only on a fast route: a pinned ``auxiliary.activity_summary`` route, or the
    main provider's own fast model when it differs from the main model. Never the main model itself."""
    from utils import is_truthy_value
    cfg = _task_config()
    if not is_truthy_value(cfg.get("enabled", True), default=True):
        return False
    provider = str(cfg.get("provider") or "auto").strip().lower()
    if provider not in {"", "auto"} or str(cfg.get("model") or "").strip() or str(cfg.get("base_url") or "").strip():
        return True
    runtime = main_runtime or {}
    main_provider, main_model = str(runtime.get("provider") or ""), str(runtime.get("model") or "")
    if not main_provider or main_provider == "auto":
        return False
    try:
        from agent.auxiliary_client import _get_aux_model_for_provider
        fast = _get_aux_model_for_provider(main_provider, prefer_fast=True)
    except Exception:
        logger.debug("activity_summary fast-model probe failed for %s", main_provider, exc_info=True)
        return False
    return bool(fast) and fast != main_model


def _timeout() -> float:
    try:
        return max(1.0, min(float(_task_config().get("timeout") or 10), 30.0))
    except (TypeError, ValueError):
        return 10.0


def call_fast_json(system: str, user: str, main_runtime: Optional[dict[str, Any]], *, max_tokens: int = _MAX_TOKENS):
    """One bounded fast-route JSON call; returns the parsed object, or None on any failure."""
    from agent.auxiliary_client import call_llm
    try:
        response = call_llm(
            task=AUX_TASK, messages=[{"role": "system", "content": system}, {"role": "user", "content": user}],
            max_tokens=max_tokens, temperature=None, timeout=_timeout(), main_runtime=main_runtime,
            extra_body={"response_format": {"type": "json_object"}}, reasoning_config={"enabled": False},
        )
        content = (response.choices[0].message.content or "").strip()
    except Exception as exc:
        logger.debug("activity_summary call failed: %s", exc, exc_info=True)
        return None
    content = re.sub(r"^```(?:json)?\s*|\s*```$", "", content)
    try:
        return json.loads(content)
    except (json.JSONDecodeError, TypeError):
        return None


# ── enrichment ───────────────────────────────────────────────────────────────────────────────

_ENRICH_SYSTEM = (
    "You label tool calls for a chat activity list. For each item return what the call is trying to do, "
    "as a short phrase of at most 8 words starting with an -ing verb (e.g. \"Checking for an existing bug "
    "report\"). Describe the intent of the attempt only: never claim it succeeded and never include secrets, "
    "paths or URLs. Choose action_category from: " + ", ".join(sorted(ACTION_CATEGORIES)) + ". Use \"search\" "
    "for lookups and \"file_bug\" only when the call creates a new bug/issue report. Reply with JSON only: "
    "{\"items\": [{\"id\": \"...\", \"purpose\": \"...\", \"action_category\": \"...\"}]}."
)


def redacted_call_input(name: str, args: Any) -> str:
    """The minimal view the fast model sees: the command or code head, redacted and truncated."""
    args = args if isinstance(args, dict) else {}
    raw = args.get("command") if name == "terminal" else args.get("code")
    text = _redacted(str(raw or ""))
    return text[:_INPUT_MAX_CHARS]


def enrich_batch(items: list[tuple[str, str, Any]], main_runtime: Optional[dict[str, Any]]) -> dict[str, dict]:
    """``[(call_id, name, args)]`` -> ``{call_id: {purpose, action_category}}`` for accepted items only."""
    if not items:
        return {}
    keyed = {str(index): item for index, item in enumerate(items[:_BATCH_MAX])}
    payload = [{"id": key, "tool": name, "input": redacted_call_input(name, args)} for key, (_cid, name, args) in keyed.items()]
    parsed = call_fast_json(_ENRICH_SYSTEM, json.dumps({"items": payload}, ensure_ascii=False), main_runtime)
    rows = parsed.get("items") if isinstance(parsed, dict) else None
    accepted: dict[str, dict] = {}
    for row in rows if isinstance(rows, list) else ():
        if not isinstance(row, dict) or str(row.get("id")) not in keyed:
            continue
        call_id, name, args = keyed[str(row.get("id"))]
        fields = validate_enrichment(row, activity_fields(name, args).get("action_category", "other"))
        if fields:
            accepted[call_id] = fields
    return accepted


class EnrichmentBatcher:
    """Per-conversation batcher: calls scheduled within a short window share one fast-route request.
    The worker thread copies the scheduling context, so the owning profile's scope travels with it."""

    def __init__(self, runtime_of: Callable[[], Optional[dict[str, Any]]]):
        self._runtime_of = runtime_of  # read per use: a /model switch changes the main route
        self._lock = threading.Lock()
        self._pending: list[tuple[str, str, Any, Callable[[dict], None]]] = []
        self._worker: Optional[threading.Thread] = None

    def schedule(self, call_id: str, name: str, args: Any, on_result: Callable[[dict], None]) -> bool:
        # Only the cheap pure check runs on the tool thread; the route probe (config, provider catalog)
        # happens on the worker so dispatch never waits on it.
        if not call_id or not needs_enrichment(name, args):
            return False
        with self._lock:
            if len(self._pending) >= _BATCH_MAX * 4:
                return False  # bounded: an overflowing burst keeps its fallback labels
            self._pending.append((call_id, name, args, on_result))
            if self._worker is None:
                context = contextvars.copy_context()
                self._worker = threading.Thread(target=context.run, args=(self._drain,), daemon=True,
                                                name="tool-activity-enrich")
                self._worker.start()
        return True

    def _drain(self) -> None:
        threading.Event().wait(_BATCH_WINDOW_S)
        while True:
            with self._lock:
                batch, self._pending = self._pending[:_BATCH_MAX], self._pending[_BATCH_MAX:]
                if not batch:
                    self._worker = None
                    return
            try:
                runtime = self._runtime_of()
                results = (enrich_batch([(cid, name, args) for cid, name, args, _cb in batch], runtime)
                           if fast_route_available(runtime) else {})
            except Exception as exc:  # enrichment is decoration; a bug here must not leak out of the thread
                logger.debug("tool activity enrichment failed: %s", exc, exc_info=True)
                results = {}
            for call_id, _name, _args, on_result in batch:
                if call_id in results:
                    try:
                        on_result(results[call_id])
                    except Exception as exc:
                        logger.debug("tool activity enrichment sink failed: %s", exc, exc_info=True)


def persist_enrichment(db: Any, session_id: str, call_id: str, name: str, fields: dict) -> bool:
    """Merge an accepted enrichment into the tool-result row(s) of *call_id* in *session_id*."""
    if db is None or not session_id or not call_id or not fields:
        return False
    rows = db.tool_result_row_ids(session_id, call_id, (name,) if name else ())
    for row_id in rows:
        db.merge_message_display_metadata(session_id, row_id, {METADATA_KEY: dict(fields)})
    return bool(rows)


class ToolActivityTracker:
    """One conversation's live purpose labels. ``start``/``complete`` return the flat fields a
    ``tool.start``/``tool.complete`` frame carries; an enrichment that lands later is published once as
    ``tool.purpose`` (same tool id, so a client updates the row in place) and merged into the stored
    tool-result row, whether it lands before or after that row is flushed, so reopen replays it."""

    def __init__(self, agent: Any):
        self._agent = agent
        self._lock = threading.Lock()
        self._open: dict[str, Optional[dict]] = {}  # running call_id -> enrichment that landed, if any
        self.publish: Optional[Callable[[str, dict], Any]] = None
        self._batcher = EnrichmentBatcher(lambda: main_runtime_from_agent(agent))

    def start(self, call_id: str, name: str, args: Any) -> dict[str, str]:
        with self._lock:
            # A provider may reuse a call id: an earlier call's label never decorates the new one.
            self._open[call_id] = None
        self._batcher.schedule(call_id, name, args, lambda result: self._landed(call_id, name, result))
        return activity_fields(name, args)

    def complete(self, call_id: str, name: str, args: Any) -> dict[str, str]:
        """Called after the tool-result row is flushed: an enrichment that landed while the call ran is
        stored onto that row now."""
        with self._lock:
            enriched = self._open.pop(call_id, None)
        if enriched:
            self._persist(call_id, name, enriched)
        from agent.tool_purpose_tense import with_done
        return with_done({**_activity_fields(name, args), **(enriched or {})})

    def _persist(self, call_id: str, name: str, fields: dict) -> bool:
        db = getattr(self._agent, "_session_db", None)
        session_id = str(getattr(self._agent, "session_id", "") or "")
        try:
            return persist_enrichment(db, session_id, call_id, name, fields)
        except Exception as exc:
            logger.debug("tool activity persist failed: %s", exc, exc_info=True)
            return False

    def _landed(self, call_id: str, name: str, fields: dict) -> None:
        with self._lock:
            running = call_id in self._open
            if running:
                self._open[call_id] = fields
        if not running:  # the row is already stored
            self._persist(call_id, name, fields)
        if self.publish is not None:
            from agent.tool_purpose_tense import with_done
            self.publish("tool.purpose", {"tool_id": call_id, "name": name, **with_done(fields)})


def tracker_for(agent: Any, publish: Optional[Callable[[str, dict], Any]] = None) -> Optional[ToolActivityTracker]:
    """The agent's tracker (one per live agent, so per conversation), its publisher refreshed."""
    if agent is None:
        return None
    tracker = getattr(agent, "_tool_activity_tracker", None)
    if not isinstance(tracker, ToolActivityTracker):
        tracker = ToolActivityTracker(agent)
        try:
            agent._tool_activity_tracker = tracker
        except AttributeError:
            return tracker
    if publish is not None:
        tracker.publish = publish
    return tracker


__all__ = [
    "ACTION_CATEGORIES",
    "AUX_TASK",
    "METADATA_KEY",
    "EnrichmentBatcher",
    "ToolActivityTracker",
    "activity_fields",
    "call_fast_json",
    "clean_purpose",
    "enrich_batch",
    "fast_route_available",
    "main_runtime_from_agent",
    "needs_enrichment",
    "persist_enrichment",
    "projected_activity",
    "redacted_call_input",
    "stored_activity",
    "tracker_for",
    "validate_enrichment",
]
