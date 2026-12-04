"""The ``publish``, ``deploy`` and ``smoke`` action kinds for the epic-run executor: the handler
contract (hermes-agent-dkt.23, task 4.2a). The real adapters are :mod:`gateway.epic_run_adapters` (4.4).

The board side (:mod:`hermes_cli.kanban_run_delivery`) reserves each action keyed to the run's
integrated SHA. Here each kind is a thin handler around an **adapter**:

* :class:`Publisher` pushes ``request.sha`` from the run's integration ref to the fork branch and
  opens or updates the PR: :class:`PublishResult` (published ref, published SHA, PR URL).
* :class:`Deployer` puts ``request.sha`` on the staging target, passing ``request.operation_id``
  (the action's stable idempotency token): :class:`DeployResult` (deployed revision, operation ID).
  A target must never redeploy a repeated operation ID.
* :class:`Smoker` runs the staging probes against the target: :class:`SmokeResult` (the revision
  staging runs, and one :class:`ProbeResult` per probe). A read: an interrupted smoke runs again.

How an adapter reports:

* return a result: the step ran (for a smoke, the board judges whether it passed);
* raise :class:`DeliveryFailed`: it definitely did not happen (nothing was pushed or deployed);
  the board tries a new round after a back-off;
* raise anything else: the outcome is unknown. The action is held and never run again; the
  adapter's ``observe`` settles it: a result means it happened, :class:`DeliveryFailed` means it
  did not, and ``None`` means it cannot tell yet (for example staging still shows the old revision),
  so it stays pending.

:func:`install` registers handlers and observers for the adapters given, and the board side.
A kind with no adapter stays reserved.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Callable, Optional, Protocol

from gateway.epic_run_executor import (
    DEFAULT_OBSERVERS,
    DEFAULT_REGISTRY,
    ActionKindRegistry,
    ActionOutcome,
    ExecutorAction,
    Observation,
    ObservedAction,
    ObserverRegistry,
)


class DeliveryFailed(Exception):
    """The step definitely did not take effect."""


# --------------------------------------------------------------------------
# Requests (built from the action's inputs)
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class PublishRequest:
    run_id: str
    operation_id: str
    sha: str
    ref: Optional[str]  # the run's integration ref, which holds ``sha``
    fork_branch: Optional[str]
    repo: Optional[str]
    fork_identity: Optional[str]
    epic_id: Optional[str]
    title: str
    issues: tuple[str, ...] = ()
    follow_ups: tuple[str, ...] = ()
    publish_branch: Optional[str] = None  # the PR branch named in terms; default: the integration branch


@dataclass(frozen=True)
class DeployRequest:
    run_id: str
    operation_id: str
    sha: str
    staging_target: str
    repo: Optional[str]


@dataclass(frozen=True)
class StagingProbe:
    criterion_id: str
    issue_id: str
    check: Optional[str]
    expected: Optional[str]
    command: Optional[str] = None


@dataclass(frozen=True)
class SmokeRequest:
    run_id: str
    operation_id: str
    sha: str
    staging_target: str
    probes: tuple[StagingProbe, ...]


# --------------------------------------------------------------------------
# Results (what the board reads: ``to_dict`` is the action's result)
# --------------------------------------------------------------------------

@dataclass(frozen=True)
class PublishResult:
    published_ref: str
    published_sha: str
    pr_url: str
    pr_number: Optional[int] = None
    no_pr_reason: Optional[str] = None  # the fork has no pull requests (not GitHub): the branch alone

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class DeployResult:
    deployed_revision: str
    operation_id: str
    staging_target: Optional[str] = None
    repeated: bool = False  # the target saw this operation ID before and did not redeploy
    target_operation_id: Optional[str] = None  # the ID as the target's command line received it

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class ProbeResult:
    criterion_id: str
    passed: bool
    detail: str = ""


@dataclass(frozen=True)
class SmokeResult:
    revision: Optional[str]  # what staging is running
    probes: tuple[ProbeResult, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict:
        return {"revision": self.revision, "probes": [asdict(p) for p in self.probes],
                "passed": bool(self.probes) and all(p.passed for p in self.probes)}


class Publisher(Protocol):
    def publish(self, request: PublishRequest) -> PublishResult: ...

    def observe(self, request: PublishRequest) -> Optional[PublishResult]: ...


class Deployer(Protocol):
    def deploy(self, request: DeployRequest) -> DeployResult: ...

    def observe(self, request: DeployRequest) -> Optional[DeployResult]: ...


class Smoker(Protocol):
    def smoke(self, request: SmokeRequest) -> SmokeResult: ...


def _tuple(value) -> tuple:
    return tuple(str(v) for v in value) if isinstance(value, (list, tuple)) else ()


def publish_request(run_id: str, operation_id: str, inputs: dict) -> PublishRequest:
    return PublishRequest(
        run_id=run_id, operation_id=operation_id, sha=str(inputs.get("sha") or ""), ref=inputs.get("ref"),
        fork_branch=inputs.get("fork_branch"), repo=inputs.get("repo"), fork_identity=inputs.get("fork_identity"),
        epic_id=inputs.get("epic_id"), title=str(inputs.get("title") or ""), issues=_tuple(inputs.get("issues")),
        follow_ups=_tuple(inputs.get("follow_ups")), publish_branch=inputs.get("publish_branch"))


def deploy_request(run_id: str, operation_id: str, inputs: dict) -> DeployRequest:
    return DeployRequest(run_id=run_id, operation_id=operation_id, sha=str(inputs.get("sha") or ""),
                         staging_target=str(inputs.get("staging_target") or ""), repo=inputs.get("repo"))


def smoke_request(run_id: str, operation_id: str, inputs: dict) -> SmokeRequest:
    probes = tuple(StagingProbe(criterion_id=str(p.get("criterion_id") or ""), issue_id=str(p.get("issue_id") or ""),
                                check=p.get("check"), expected=p.get("expected"), command=p.get("command"))
                   for p in inputs.get("probes") or [] if isinstance(p, dict))
    return SmokeRequest(run_id=run_id, operation_id=operation_id, sha=str(inputs.get("sha") or ""),
                        staging_target=str(inputs.get("staging_target") or ""), probes=probes)


# --------------------------------------------------------------------------
# Handlers and observers
# --------------------------------------------------------------------------

def _run(call: Callable[[], object]) -> ActionOutcome:
    try:
        result = call()
    except DeliveryFailed as exc:
        return ActionOutcome("failed", {"error": str(exc)}, reason=str(exc) or "it did not take effect")
    return ActionOutcome("succeeded", result.to_dict())  # any other exception: the executor records unknown


def _observe(call: Callable[[], object]) -> Observation:
    try:
        result = call()
    except DeliveryFailed as exc:
        return Observation("failed", {"error": str(exc)}, reason=str(exc) or "it did not take effect")
    if result is None:
        return Observation("pending", reason="the target cannot tell yet")
    return Observation("succeeded", result.to_dict())


def make_publish_handler(publisher: Publisher) -> Callable[[ExecutorAction], ActionOutcome]:
    def publish(action: ExecutorAction) -> ActionOutcome:
        return _run(lambda: publisher.publish(publish_request(action.run_id, action.operation_id, action.inputs)))
    return publish


def make_publish_observer(publisher: Publisher) -> Callable[[ObservedAction], Observation]:
    def observe(target: ObservedAction) -> Observation:
        return _observe(lambda: publisher.observe(publish_request(target.run_id, target.operation_id, target.inputs)))
    return observe


def make_deploy_handler(deployer: Deployer) -> Callable[[ExecutorAction], ActionOutcome]:
    def deploy(action: ExecutorAction) -> ActionOutcome:
        return _run(lambda: deployer.deploy(deploy_request(action.run_id, action.operation_id, action.inputs)))
    return deploy


def make_deploy_observer(deployer: Deployer) -> Callable[[ObservedAction], Observation]:
    def observe(target: ObservedAction) -> Observation:
        return _observe(lambda: deployer.observe(deploy_request(target.run_id, target.operation_id, target.inputs)))
    return observe


def make_smoke_handler(smoker: Smoker) -> Callable[[ExecutorAction], ActionOutcome]:
    def smoke(action: ExecutorAction) -> ActionOutcome:
        return _run(lambda: smoker.smoke(smoke_request(action.run_id, action.operation_id, action.inputs)))
    return smoke


def install(
    *, publisher: Optional[Publisher] = None, deployer: Optional[Deployer] = None, smoker: Optional[Smoker] = None,
    registry: Optional[ActionKindRegistry] = None, observers: Optional[ObserverRegistry] = None,
) -> None:
    """Register the handlers (and observers) for the adapters given, the ``closeout`` step, and the
    board side's phase."""
    from hermes_cli import kanban_run_delivery as board_side
    registry = DEFAULT_REGISTRY if registry is None else registry
    observers = DEFAULT_OBSERVERS if observers is None else observers
    if publisher is not None:
        registry.register("publish", make_publish_handler(publisher))
        observers.register("publish", make_publish_observer(publisher))
    if deployer is not None:
        registry.register("deploy", make_deploy_handler(deployer))
        observers.register("deploy", make_deploy_observer(deployer))
    if smoker is not None:
        registry.register("smoke", make_smoke_handler(smoker))
    # The last delivery step needs no adapter: it cleans up the run's own checkouts (dkt.55).
    from gateway import epic_run_closeout
    epic_run_closeout.install(registry=registry, observers=observers)
    board_side.install()


__all__ = [
    "DeliveryFailed", "DeployRequest", "DeployResult", "Deployer", "ProbeResult", "PublishRequest",
    "PublishResult", "Publisher", "SmokeRequest", "SmokeResult", "Smoker", "StagingProbe", "deploy_request",
    "install", "make_deploy_handler", "make_deploy_observer", "make_publish_handler", "make_publish_observer",
    "make_smoke_handler", "publish_request", "smoke_request",
]
