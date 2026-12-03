"""``hermes kanban qualify-route <route> [--model M] [--driver scripted|live]`` (hermes-agent-dkt.28,
task 6.2; the live driver is hermes-agent-dkt.33, task 6.7).

Runs the route's lane qualification suite (:mod:`hermes_cli.kanban_route_qualification`) and
records the result on the current board, where kickoff and admission read it.
"""

from __future__ import annotations

import argparse
import json
import sys


def cmd_qualify_route(args: argparse.Namespace) -> int:
    from hermes_cli import kanban_db_connect as kbc
    from hermes_cli import kanban_route_qualification as q
    from hermes_cli.config import load_config
    from hermes_cli.kanban_output import _err
    from hermes_cli.kanban_run_worker_sandbox import SandboxConfigError

    config = load_config() or {}
    kanban = config.get("kanban") if isinstance(config.get("kanban"), dict) else {}
    try:
        spec = q.route_spec(kanban, args.route)
        factory = q.harness_for(spec, config, getattr(args, "driver", None) or "scripted")
    except (q.QualificationError, SandboxConfigError) as exc:
        return _err(f"kanban qualify-route: {exc}")
    as_json = bool(getattr(args, "json", False))

    def progress(check: q.CheckResult) -> None:
        if not as_json:
            mark = "pass" if check.passed else ("note" if check.informational else "FAIL")
            print(f"  [{mark}] {check.name}", file=sys.stderr, flush=True)

    with kbc.connect_closing() as conn:
        try:
            result = q.run_suite(conn, spec, getattr(args, "model", None), factory, progress=progress)
        except q.QualificationError as exc:
            return _err(f"kanban qualify-route: {exc}")
    if as_json:
        print(json.dumps({**result.evidence(), "provider": result.provider, "model": result.model,
                          "lane": result.lane, "adapter": result.adapter,
                          "adapter_version": result.adapter_version, "vendor_cli": result.vendor_cli,
                          "vendor_cli_version": result.vendor_cli_version, "passed": result.passed,
                          "driver": result.driver, "record_id": result.record_id}, indent=2, sort_keys=True))
    else:
        print(q.format_report(result))
    return 0 if result.passed else 1
