"""Self-build (``docs/self-build-protocol.md``): the owner tags ``@Hermes`` in a chat, the gateway
files an issue, an agent works it and a dev build is published; promote and rollback are owner
actions. ``selfbuild.*`` methods and the ``selfbuild.run`` event. Probed by clients: an older
Hermes answers ``-32601``. An unknown run id answers ``-32004``.
"""
from typing import Literal

from pydantic import Field

from .base import Payload, Result
from .common import ProfileParams
from .registry import event, method

Target = Literal["app", "gateway"]
Channel = Literal["dev", "stable"]
State = Literal["filing", "needs_input", "working", "checking", "building", "ready", "promoting", "promoted",
                "failed", "abandoned", "rolled_back"]
Action = Literal["answer", "abandon", "retry", "promote", "rollback"]


class SelfBuildApk(Result):
    sha256: str
    size: int
    package: str


class SelfBuildGateway(Result):
    url: str
    api_port: int
    healthy: bool


class SelfBuildBuild(Result):
    id: str
    target: Target
    channel: Channel
    version: str
    tag: str
    commit: str
    notes: str
    created_at: float
    # Set for an app build; fetch the bytes from GET /api/selfbuild/builds/{id}/apk.
    apk: SelfBuildApk | None
    # Set for a gateway dev build: where the dev instance answers.
    gateway: SelfBuildGateway | None
    # Dev builds only: the other fixes waiting on dev that this build also carries, and the ones
    # it could not carry because they do not merge with it. Each is {bead_id, title}.
    includes: list[dict] = []
    left_out: list[dict] = []


class SelfBuildOrigin(Result):
    session_id: str | None
    session_title: str | None
    platform: str | None
    project_name: str | None


class SelfBuildError(Result):
    # The state the run was in when it failed, or ``interrupted`` after a restart.
    phase: str
    summary: str
    log_tail: str


class SelfBuildOption(Result):
    id: str
    label: str


class SelfBuildQuestion(Result):
    text: str
    options: list[SelfBuildOption]


class SelfBuildRun(Result):
    id: str
    created_at: float
    updated_at: float
    state: State
    target: Target | None
    kind: Literal["bug", "feature", "idea"]
    title: str
    request: str
    bead_id: str | None
    origin: SelfBuildOrigin
    phase_text: str
    attempt: int
    build: SelfBuildBuild | None
    error: SelfBuildError | None
    question: SelfBuildQuestion | None
    # What the server accepts for this run now.
    actions: list[Action]


class SelfBuildSlot(Result):
    current: SelfBuildBuild | None
    # The last working build before ``current``: what a rollback returns to.
    previous: SelfBuildBuild | None


class SelfBuildChannel(Result):
    dev: SelfBuildSlot
    stable: SelfBuildSlot


class SelfBuildChannels(Result):
    app: SelfBuildChannel
    gateway: SelfBuildChannel


class SelfBuildListParams(ProfileParams):
    limit: int = Field(default=50, ge=1, le=200)
    include_closed: bool = True


class SelfBuildIdParams(ProfileParams):
    id: str = Field(min_length=1, max_length=64)


class SelfBuildStartParams(ProfileParams):
    text: str = Field(min_length=1, max_length=20000)
    session_id: str | None = None
    target: Target | None = None


class SelfBuildAnswerParams(SelfBuildIdParams):
    option_id: str | None = None
    text: str | None = Field(default=None, max_length=20000)


class SelfBuildRollbackParams(ProfileParams):
    target: Target
    channel: Channel


class SelfBuildLogParams(SelfBuildIdParams):
    tail: int = Field(default=200, ge=1, le=2000)


class SelfBuildListResult(Result):
    # Newest first.
    runs: list[SelfBuildRun]
    channels: SelfBuildChannels
    # False when selfbuild.enabled is off: runs are still listed, tags are ordinary text.
    enabled: bool = True


class SelfBuildRunResult(Result):
    run: SelfBuildRun


class SelfBuildRollbackResult(Result):
    channels: SelfBuildChannels
    # The run whose build was rolled back, when self-build made it.
    run: SelfBuildRun | None = None


class SelfBuildLogResult(Result):
    text: str


class SelfBuildRunPayload(Payload):
    run: SelfBuildRun
    channels: SelfBuildChannels


method("selfbuild.list", params=SelfBuildListParams, result=SelfBuildListResult,
       doc="Self-build runs, newest first, and the build channels.")
method("selfbuild.get", params=SelfBuildIdParams, result=SelfBuildRunResult, doc="One self-build run.")
method("selfbuild.start", params=SelfBuildStartParams, result=SelfBuildRunResult,
       doc="Start a self-build run without a tag. Owner only.")
method("selfbuild.answer", params=SelfBuildAnswerParams, result=SelfBuildRunResult,
       doc="Answer the question of a run in needs_input. Owner only.")
method("selfbuild.abandon", params=SelfBuildIdParams, result=SelfBuildRunResult,
       doc="Stop a run; its branch is kept. Owner only.")
method("selfbuild.retry", params=SelfBuildIdParams, result=SelfBuildRunResult,
       doc="A new attempt of a failed or abandoned run on the same bead. Owner only.")
method("selfbuild.promote", params=SelfBuildIdParams, result=SelfBuildRunResult,
       doc="Promote a ready dev build to the main channel; answers with the run in promoting. Owner only.")
method("selfbuild.rollback", params=SelfBuildRollbackParams, result=SelfBuildRollbackResult,
       doc="Return a channel to its previous build. Owner only.")
method("selfbuild.log", params=SelfBuildLogParams, result=SelfBuildLogResult, doc="The tail of a run's log.")
event("selfbuild.run", SelfBuildRunPayload,
      doc="A run changed state or phase. Sent to every connected client of the owner; session_id on the "
          "envelope is the origin session, or absent.")
