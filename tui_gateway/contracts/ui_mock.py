"""MockStudio (``methods_mock.py``; field-level wire contract: docs/ui-surfaces.md, part "Mock")."""

from __future__ import annotations

from .base import JsonValue, Payload, Result
from .common import SessionParams
from .registry import event, method

_REFUSALS = "A refusal is an error whose data.reason names the rule (unknown_surface, invalid_reason, ...)."


class MockWaiveParams(SessionParams):
    surface_id: str | None = None  # the mock; absent for a first render that was never stored
    name: str | None = None  # the mock's name when it has no surface id yet
    rule: str  # a lint rule id, SLOP-01..10 or REQ-1..3; structural checks are never waivable
    reason: str  # 1 to 200 characters, the owner's words


class MockOwnerResult(Result):
    surface_id: str | None = None
    revision: int | None = None
    stored: bool | None = None  # ui.mock.waive: the refused attempt now passes and was stored
    failures: list[JsonValue] | None = None  # ui.mock.waive: the rules that still fail


method("ui.mock.waive", params=MockWaiveParams, result=MockOwnerResult,
       doc="The owner waives one lint rule for one mock with a reason. The mock's latest refused attempt is "
           "linted again without it: stored as the next revision when it passes, else the remaining failures "
           "come back. The model's next turn is told. " + _REFUSALS)


class MockUnwaiveParams(SessionParams):
    surface_id: str
    rule: str


method("ui.mock.unwaive", params=MockUnwaiveParams, result=MockOwnerResult,
       doc="The owner removes a waiver; stored as the next revision, so the next edit lints that rule. " + _REFUSALS)


class MockTargetsParams(SessionParams):
    surface_id: str
    targets: list[str]  # pack ids: android-m3e, ios-26, macos-26, web-saas


method("ui.mock.targets", params=MockTargetsParams, result=MockOwnerResult,
       doc="The owner keeps a target platform set for a mock from the Studio; stored on the next revision. "
           + _REFUSALS)


class MockRefusedPayload(Payload):
    name: str
    surface_id: str | None = None  # absent for a first render
    failures: list[JsonValue]  # [{rule, text, mids}]


event("ui.mock.refused", MockRefusedPayload,
      doc="A mock_render or mock_edit was refused by the lint rules; nothing was stored. The Studio's findings "
          "sheet shows the failures and offers the owner a waiver.")


class MockPosterGetParams(SessionParams):
    surface_id: str
    poster_id: str  # a reference from the mock's envelope payload.posters


class MockPosterGetResult(Result):
    poster_id: str
    content_type: str
    bytes: int
    data_base64: str


method("ui.mock.poster.get", params=MockPosterGetParams, result=MockPosterGetResult,
       doc="The PNG of one poster of a mock of this session. 4004 with data.reason unknown_surface or "
           "poster_unavailable (not rendered, or not one of this mock's posters).")


class MockPostersPayload(Payload):
    surface_id: str
    revision: int
    posters: list[JsonValue]  # [{poster_id, pack, state, width_class}], the cached ones
    poster_status: str  # ready, pending or unavailable


event("ui.mock.posters", MockPostersPayload,
      doc="A mock revision's posters were rendered in the background: fetch them with ui.mock.poster.get.")
