"""Assist service (``methods_assist.py``, OpenSpec ``assist-service``): settings, prompt triage, branch
with context, wiki capture and search, and mind maps. The Android client is coded against
``docs/assist-protocol.md`` in hermes-compose; these models are that document's shapes.

Every method that asks a model has a hard deadline and answers its documented fallback (never an error)
when the model is late or its reply is malformed. No result carries a token or a key.
"""

from __future__ import annotations

from .base import JsonValue, Params, Result, WireEnum
from .common import ProfileParams, SessionParams
from .registry import method

# ── settings ──────────────────────────────────────────────────────────────────────────────────


class AssistSpeed(WireEnum):
    fast = "fast"
    balanced = "balanced"
    deep = "deep"


class AssistCaptureMode(WireEnum):
    off = "off"
    suggest = "suggest"
    auto = "auto"


class AssistModel(Result):
    provider: str
    id: str
    label: str


class AssistCandidate(AssistModel):
    """A model the gateway can call off-turn. ``subscription`` routes come first; ``available`` is false
    for a configured model this install no longer offers."""

    subscription: bool
    speed: AssistSpeed
    available: bool


class AssistRouteSettings(Result):
    """``quick_model`` / ``judge_model`` null = the gateway picks (the fastest available subscription
    model; the judge follows the quick model)."""

    quick_model: AssistModel | None = None
    judge_model: AssistModel | None = None
    candidates: list[AssistCandidate]


class AssistEnrichSettings(Result):
    eagerness: int


class AssistCaptureSettings(Result):
    mode: AssistCaptureMode
    wiki_path: str
    available: bool


class AssistAvailability(Result):
    available: bool


class AssistMindmapSettings(Result):
    folder: str
    available: bool


class AssistSettingsResult(Result):
    route: AssistRouteSettings
    enrich: AssistEnrichSettings
    capture: AssistCaptureSettings
    drift: AssistAvailability
    mindmap: AssistMindmapSettings


class AssistModelChange(Params):
    provider: str
    id: str
    label: str | None = None


class AssistRouteChanges(Params):
    """``quick_model`` / ``judge_model``: an object sets it, an explicit null clears it, absent keeps it.
    ``candidates`` is read-only and ignored, so a client may send back the object it was given."""

    quick_model: AssistModelChange | None = None
    judge_model: AssistModelChange | None = None
    candidates: JsonValue | None = None


class AssistEnrichChanges(Params):
    eagerness: int | None = None


class AssistCaptureChanges(Params):
    mode: AssistCaptureMode | None = None
    wiki_path: str | None = None
    available: bool | None = None  # read-only, ignored


class AssistMindmapChanges(Params):
    folder: str | None = None
    available: bool | None = None  # read-only, ignored


class AssistSettingsSetParams(ProfileParams):
    """Only the fields sent change."""

    route: AssistRouteChanges | None = None
    enrich: AssistEnrichChanges | None = None
    capture: AssistCaptureChanges | None = None
    drift: JsonValue | None = None  # read-only, ignored
    mindmap: AssistMindmapChanges | None = None


# ── triage ────────────────────────────────────────────────────────────────────────────────────


class AssistRoute(WireEnum):
    main = "main"
    quick = "quick"
    delegate = "delegate"


class AssistTier(WireEnum):
    trivial = "trivial"
    lookup = "lookup"
    moderate = "moderate"
    deep = "deep"
    agentic = "agentic"


class AssistVerdictSource(WireEnum):
    rule = "rule"
    judge = "judge"
    fallback = "fallback"


class AssistDriftLabel(WireEnum):
    continuation = "continuation"
    elaboration = "elaboration"
    tangent = "tangent"
    new_topic = "new_topic"


class AssistRouteVerdict(Result):
    """``quick_model`` is set only when ``route`` is ``quick``."""

    route: AssistRoute
    tier: AssistTier
    confidence: float
    reason: str
    source: AssistVerdictSource
    quick_model: AssistModel | None = None


class AssistDriftVerdict(Result):
    label: AssistDriftLabel
    confidence: float
    title: str
    short: bool
    source: AssistVerdictSource


class AssistTriageParams(SessionParams):
    text: str = ""
    want: list[str] | None = None  # "route" and/or "drift"; absent = both
    attachments: int | None = None
    code_session: bool | None = None


class AssistTriageResult(Result):
    """A key not in ``want`` is absent."""

    route: AssistRouteVerdict | None = None
    drift: AssistDriftVerdict | None = None
    elapsed_ms: int


# ── branch with context ───────────────────────────────────────────────────────────────────────


class AssistBranchParams(SessionParams):
    text: str = ""
    title: str | None = None
    idempotency_key: str | None = None


class AssistBranchResult(Result):
    """The stored child chat. It has no runtime yet: open it with ``session.resume`` on
    ``stored_session_id``, then send the first message."""

    stored_session_id: str
    title: str
    summary: str


class AssistMergeBackParams(SessionParams):
    parent_session_id: str | None = None


class AssistTextResult(Result):
    text: str


# ── wiki capture and search ───────────────────────────────────────────────────────────────────


class AssistCaptureKind(WireEnum):
    fact = "fact"
    decision = "decision"
    howto = "howto"
    reference = "reference"
    idea = "idea"


class AssistCaptureItem(Result):
    id: str
    title: str
    kind: AssistCaptureKind
    body_md: str
    tags: list[str]
    confidence: float


class AssistCaptureParams(SessionParams):
    since_row_id: int | None = None


class AssistCaptureResult(Result):
    items: list[AssistCaptureItem]
    round_summary: str


class AssistCaptureItemInput(Params):
    id: str | None = None
    title: str
    kind: str | None = None
    body_md: str
    tags: list[str] | None = None
    confidence: float | None = None


class AssistCaptureSaveParams(SessionParams):
    items: list[AssistCaptureItemInput]


class AssistSavedNote(Result):
    path: str  # relative to the wiki root
    title: str


class AssistRefusedNote(Result):
    title: str
    reason: str  # "secret" | "incomplete"


class AssistCaptureSaveResult(Result):
    saved: list[AssistSavedNote]
    refused: list[AssistRefusedNote]


class AssistWikiSearchParams(ProfileParams):
    query: str = ""
    limit: int | None = None


class AssistWikiHit(Result):
    path: str  # relative to the wiki root
    title: str
    snippet: str


class AssistWikiSearchResult(Result):
    hits: list[AssistWikiHit]


# ── mind maps ─────────────────────────────────────────────────────────────────────────────────


class AssistNotesListParams(ProfileParams):
    kind: str = "mindmap"


class AssistNoteSummary(Result):
    name: str
    title: str
    modified_at: float  # Unix seconds
    hash: str
    nodes: int


class AssistNotesListResult(Result):
    notes: list[AssistNoteSummary]


class AssistNoteParams(ProfileParams):
    kind: str = "mindmap"
    name: str


class AssistNoteResult(Result):
    name: str
    content: str
    hash: str


class AssistNotePutParams(AssistNoteParams):
    """Without ``base_hash`` the note must be new; with it the stored note must still have that hash.
    Otherwise error ``4090`` with ``data: {content, hash}`` (the current note) and nothing is written."""

    content: str
    base_hash: str | None = None


class AssistNotePutResult(Result):
    name: str
    hash: str


class AssistEmptyResult(Result):
    pass


class AssistMindmapExpandParams(ProfileParams):
    root: str = ""
    path: list[str] | None = None
    siblings: list[str] | None = None
    children: list[str] | None = None
    session_id: str | None = None


class AssistMindmapChild(Result):
    text: str
    note: str | None = None


class AssistMindmapExpandResult(Result):
    """Up to 6 children; empty when the model did not answer in time."""

    children: list[AssistMindmapChild]


class AssistMindmapFromChatResult(Result):
    title: str
    markdown: str


# ── methods ───────────────────────────────────────────────────────────────────────────────────

method("assist.settings.get", params=ProfileParams, result=AssistSettingsResult,
       doc="Assist settings: routing models and candidates, enrich eagerness, wiki capture, mind maps.")
method("assist.settings.set", params=AssistSettingsSetParams, result=AssistSettingsResult,
       doc="Change assist settings (config `assist:`); a managed install answers 4006.")
method("assist.triage", params=AssistTriageParams, result=AssistTriageResult,
       doc="Where a prompt should run and whether it left the chat's topic: rules first, then one judge call (2.5 s).")
method("assist.branch", params=AssistBranchParams, result=AssistBranchResult,
       doc="A new chat for a topic that left this one: no copied history, a model-only context note instead.")
method("assist.merge_back", params=AssistMergeBackParams, result=AssistTextResult,
       doc="What a branch concluded (at most 120 words), to post into its parent.")
method("assist.capture", params=AssistCaptureParams, result=AssistCaptureResult,
       doc="Up to 5 things from the chat worth keeping in the wiki; an empty list is normal.")
method("assist.capture.save", params=AssistCaptureSaveParams, result=AssistCaptureSaveResult,
       doc="Write items as new notes in the wiki inbox; never overwrites, refuses secrets.")
method("assist.wiki.search", params=AssistWikiSearchParams, result=AssistWikiSearchResult,
       doc="Search the configured wiki (read-only).")
method("assist.notes.list", params=AssistNotesListParams, result=AssistNotesListResult,
       doc="Mind maps in the wiki's mind map folder, newest first.")
method("assist.notes.get", params=AssistNoteParams, result=AssistNoteResult, doc="One mind map note.")
method("assist.notes.put", params=AssistNotePutParams, result=AssistNotePutResult,
       doc="Create or replace a mind map; a stale base_hash answers 4090 with the current note.")
method("assist.notes.delete", params=AssistNoteParams, result=AssistEmptyResult,
       doc="Move a mind map to the vault's trash folder.")
method("assist.mindmap.expand", params=AssistMindmapExpandParams, result=AssistMindmapExpandResult,
       doc="New children for one mind map node, none repeating a sibling or child.")
method("assist.mindmap.from_chat", params=SessionParams, result=AssistMindmapFromChatResult,
       doc="A chat as a mind map note (at most 40 nodes on 4 levels).")
