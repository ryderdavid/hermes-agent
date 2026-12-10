"""``hermes selfbuild``: the owner's Terminal side of self-build (``docs/self-build-protocol.md``).

``hermes selfbuild dev-gateway install|start|stop|status|deploy <ref>|rollback`` manages the DEV
gateway instance: a second checkout of the gateway repository (``.worktrees/dev-channel``) run by
its own launchd jobs on its own ports and profile. It never names the live jobs. ``hermes
selfbuild list`` prints the runs and channels.
"""

from __future__ import annotations

import json
import sys


def _service():
    from gateway.selfbuild.service import get_service
    return get_service()


def _dev_gateway():
    from gateway.selfbuild.devgateway import DevGateway
    from gateway.selfbuild.settings import load_settings
    service = _service()
    return DevGateway(load_settings(), service.store.root / "dev-gateway")


def _print_status(status: dict) -> None:
    print(f"installed: {'yes' if status.get('installed') else 'no'}")
    for key in ("checkout", "profile_home", "commit", "previous", "api_port", "dashboard_port"):
        if status.get(key) is not None:
            print(f"{key}: {status[key]}")
    print(f"health: {status.get('unhealthy') or 'ok'}")
    for label, loaded in (status.get("jobs") or {}).items():
        print(f"job {label}: {'loaded' if loaded else 'not loaded'}")


def _cmd_dev_gateway(args) -> int:
    from gateway.selfbuild.devgateway import DeployFailed
    dev, action = _dev_gateway(), args.dev_gateway_action
    try:
        verbs = {"install": lambda: dev.install(args.ref), "start": dev.start, "stop": dev.stop,
                 "deploy": lambda: dev.deploy(args.ref), "rollback": dev.rollback, "status": lambda: None}
        verbs[action]()
        status = dev.status()
    except DeployFailed as failure:
        print(f"Failed: {failure}", file=sys.stderr)
        if failure.detail:
            print(f"  {failure.detail}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(status, default=str))
    else:
        _print_status(status)
    return 0


def _cmd_list(args) -> int:
    listing = _service().list(args.limit)
    if args.json:
        print(json.dumps(listing))
        return 0
    for run in listing["runs"]:
        bead = run["bead_id"] or "-"
        print(f"{run['id']}  {run['state']:<11} {run['target'] or '?':<7} {bead:<16} {run['title'] or run['request'][:60]}")
    for target, channels in listing["channels"].items():
        for channel, slot in channels.items():
            current = slot["current"]
            print(f"{target} {channel}: {current['version'] + ' (' + current['tag'] + ')' if current else 'none'}")
    return 0


def build_selfbuild_parser(subparsers) -> None:
    """Attach the ``selfbuild`` subcommand to ``subparsers``."""
    parser = subparsers.add_parser(
        "selfbuild", help="Self-build: the dev gateway instance and the run list",
        description="Self-build helpers. Runs start from an @Hermes message in a chat; promote and "
                    "rollback happen in the app's Improvements screen.")
    actions = parser.add_subparsers(dest="selfbuild_action", required=True)

    listing = actions.add_parser("list", help="List self-build runs and the build channels")
    listing.add_argument("--limit", type=int, default=50)
    listing.add_argument("--json", action="store_true", help="Print JSON")
    listing.set_defaults(func=_cmd_list)

    dev = actions.add_parser(
        "dev-gateway", help="Manage the dev gateway instance (separate checkout, ports and launchd jobs)",
        description="The dev gateway runs the dev channel of the gateway on its own profile and ports "
                    "(selfbuild.dev_gateway in config.yaml). It is separate from the live gateway.")
    dev_actions = dev.add_subparsers(dest="dev_gateway_action", required=True)
    for name, text in (("install", "Create the checkout, profile and launchd jobs, then start them"),
                       ("start", "Load the launchd jobs"), ("stop", "Unload the launchd jobs"),
                       ("status", "Show what is installed and whether it is healthy"),
                       ("deploy", "Check out a commit, restart, and return to the previous commit if unhealthy"),
                       ("rollback", "Return to the previous commit")):
        sub = dev_actions.add_parser(name, help=text, description=text)
        if name == "install":
            sub.add_argument("ref", nargs="?", default=None, help="Commit, tag or branch (default: the release branch)")
        if name == "deploy":
            sub.add_argument("ref", help="Commit, tag or branch to run")
        sub.add_argument("--json", action="store_true", help="Print JSON")
        sub.set_defaults(func=_cmd_dev_gateway)
