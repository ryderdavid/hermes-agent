"""The Android project board's reads (hermes-android OpenSpec change ``project-board-live-execution``):
``projects.beads`` / ``projects.beads.issue`` (``hermes_cli/project_beads.py``) and ``epic_runs.live`` /
``epic_runs.card`` (``hermes_cli/project_epic_runs.py``). All four are read-only and profile-scoped,
take no path or command from the caller, and are probed: an older Hermes answers ``-32601``.
"""
from pydantic import Field

from .base import Result
from .common import ProfileParams
from .registry import method


class ProjectBoardParams(ProfileParams):
    id: str = Field(min_length=1)


class ProjectBeadsIssueParams(ProfileParams):
    id: str = Field(min_length=1)
    issue_id: str = Field(min_length=1, max_length=128)


class EpicRunCardParams(ProfileParams):
    # The project: its Kanban board holds the run.
    id: str = Field(min_length=1)
    run_id: str = Field(min_length=1)
    issue_id: str = Field(min_length=1, max_length=200)


class BeadRow(Result):
    id: str
    title: str
    # Beads's own status (open, in_progress, blocked, closed, deferred...).
    status: str
    # in_progress | ready | blocked | done | open | deferred | pinned | hooked: ready and blocked as
    # ``bd ready`` and ``bd blocked`` report them.
    board_status: str
    priority: int | None
    issue_type: str | None
    labels: list[str]
    assignee: str | None
    # Open prerequisites (``bd blocked``) and open issues that wait on this one (``blocks`` links).
    waiting_on: int
    unlocks: int
    updated_at: str | None
    closed_at: str | None


class ProjectBeadsResult(Result):
    project_id: str
    read_at: int
    beads_present: bool
    # Every open issue up to 500, then the newest closed ones (at most 100).
    issues: list[BeadRow]
    done_total: int
    # Open issues did not all fit.
    truncated: bool


class BeadLink(Result):
    id: str
    title: str | None
    status: str | None


class BeadDetail(BeadRow):
    description: str | None
    design: str | None
    acceptance_criteria: str | None
    # A Markdown list's items when the criteria are one, else the whole text as one item.
    acceptance_items: list[str]
    notes: str | None
    created_at: str | None
    close_reason: str | None
    comment_count: int
    waiting_on_issues: list[BeadLink]
    unlocks_issues: list[BeadLink]
    parent: BeadLink | None


class ProjectBeadsIssueResult(Result):
    project_id: str
    issue: BeadDetail


class RunRoute(Result):
    provider: str
    model: str


class EpicRunSummary(Result):
    run_id: str
    epic_id: str
    status: str
    total: int
    done: int
    live: int
    needs_you: int


class EpicRunCard(Result):
    run_id: str
    issue_id: str
    task_id: str | None
    # waiting | running | handed_off | verifying | accepted | integrating | integrated | done | parked |
    # blocked | in_review | unknown: ``issue_phase``'s phase, the one ``/epic status`` prints.
    phase: str
    phase_label: str
    detail: str | None
    attempt: int | None
    live: bool
    needs_you: bool
    route: RunRoute | None
    attempt_started_at: int | None


class EpicRunsLiveResult(Result):
    project_id: str
    runs: list[EpicRunSummary]
    cards: list[EpicRunCard]
    # The board's newest task event id: a reply with a lower cursor is older than one already shown.
    cursor: int


class JourneyStep(Result):
    # done | active | pending | failed | not_reported
    state: str


class PickedUp(JourneyStep):
    at: int | None = None
    route: RunRoute | None = None
    base_sha: str | None = None


class Attempt(Result):
    n: int
    status: str
    outcome: str | None
    started_at: int
    ended_at: int | None
    error: str | None
    route: RunRoute | None


class Evidence(Result):
    criterion: str
    evidence: str


class Handoff(JourneyStep):
    at: int | None = None
    handoff_id: str | None = None
    status: str | None = None
    summary: str | None = None
    evidence: list[Evidence] = []
    changed_paths: int | None = None


class Check(Result):
    name: str
    passed: bool


class Probe(Result):
    criterion: str
    passed: bool | None


class Verification(JourneyStep):
    checks: list[Check] = []
    probes: list[Probe] = []
    reason: str | None = None


class Landing(JourneyStep):
    sha: str | None = None


class EpicRunCardResult(EpicRunCard):
    picked_up: PickedUp
    attempts: list[Attempt]
    handoff: Handoff
    verification: Verification
    landing: Landing
    closed_in_beads: JourneyStep
    cursor: int


method("projects.beads", params=ProjectBoardParams, result=ProjectBeadsResult,
       doc="One project's Beads issues for its board, read with bd in the project's primary folder.")
method("projects.beads.issue", params=ProjectBeadsIssueParams, result=ProjectBeadsIssueResult,
       doc="One Beads issue in full, with what it waits on and what it unlocks.")
method("epic_runs.live", params=ProjectBoardParams, result=EpicRunsLiveResult,
       doc="The open epic runs on a project's repository and each required issue's current phase.")
method("epic_runs.card", params=EpicRunCardParams, result=EpicRunCardResult,
       doc="One required issue's journey in an epic run: picked up, attempts, handoff, verification, landing, closure.")
