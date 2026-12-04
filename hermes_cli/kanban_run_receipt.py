"""One receipt per delivery (beads-epic-runner Decision 14; hermes-agent-dkt.25, task 4.4).

A delivered run sends exactly one receipt to its originating chat. It is a run message
(:func:`hermes_cli.kanban_epic_runs.record_message`, kind ``receipt``) with the stable key
``receipt``, recorded by a delivered hook (:func:`hermes_cli.kanban_run_delivery.register_delivered_hook`)
in the same transaction that marks the run delivered. So the receipt exists exactly when the run
is delivered, a run delivers once, and a restart redelivers the same message ID, which the chat
replaces in place (5.1's message mechanism).

The receipt names the PR (or the published branch, when the fork has no pull requests), the
deployed revision and its operation ID, every staging probe result, the named observations, the
follow-ups, the cleanup (hermes-agent-dkt.55), the peak overlap and the elapsed time. A run without a deploy grant ends at the open PR,
and its receipt asks whether that revision should go to staging.

It also names each issue's worker route (task 7.1a, hermes-agent-dkt.35): the provider, model,
lane and adapter of the issue's last attempt (``epic_run_attempt_routes``), with the adapter and
vendor CLI versions of the qualification record that was current when that attempt was claimed
(admission refuses a route whose installed versions differ from that record).
"""

from __future__ import annotations

from typing import Any

from hermes_cli import kanban_epic_runs as runs

RECEIPT_KEY = "receipt"
RECEIPT_KIND = "receipt"
HOOK_NAME = "receipt"


def _elapsed(seconds: int) -> str:
    seconds = max(0, int(seconds))
    hours, rest = divmod(seconds, 3600)
    minutes = rest // 60
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m"
    return f"{seconds}s"


def _probe_line(probe: Any) -> str:
    if not isinstance(probe, dict):
        return f"  {probe}"
    verdict = "passed" if probe.get("passed") is True else "FAILED"
    detail = str(probe.get("detail") or "").strip().splitlines()
    return f"  {probe.get('criterion_id')}: {verdict}" + (f" ({detail[-1][:160]})" if detail else "")


def route_lines(conn, run_id: str) -> list[str]:
    """Each issue's worker route and versions, from its last attempt; [] for a run without routes."""
    try:
        rows = conn.execute(
            "SELECT r.issue_id, r.provider, r.model, r.lane, r.adapter, r.recorded_at FROM epic_run_attempt_routes r "
            "WHERE r.run_id = ? AND r.attempt_run_id = (SELECT MAX(attempt_run_id) FROM epic_run_attempt_routes "
            "WHERE run_id = r.run_id AND issue_id = r.issue_id) ORDER BY r.issue_id", (run_id,)).fetchall()
    except Exception:  # no route table yet: nothing to name
        return []
    if not rows:
        return []
    lines = ["Routes:"]
    for row in rows:
        try:
            record = conn.execute(
                "SELECT id, adapter_version, vendor_cli, vendor_cli_version FROM epic_run_route_qualifications "
                "WHERE provider = ? AND model = ? AND lane IS ? AND recorded_at <= ? ORDER BY id DESC LIMIT 1",
                (row["provider"], row["model"], row["lane"], row["recorded_at"])).fetchone()
        except Exception:
            record = None
        where = [f"{row['lane']} lane" if row["lane"] else None, f"adapter {row['adapter']}" if row["adapter"] else None]
        if record is not None:
            versions = [f"adapter version {record['adapter_version']}" if record["adapter_version"] else None,
                        f"{record['vendor_cli']} {record['vendor_cli_version']}" if record["vendor_cli"] else None,
                        f"qualification record {record['id']}"]
        else:
            versions = ["no qualification record"]
        detail = "; ".join(x for x in [", ".join(w for w in where if w), ", ".join(v for v in versions if v)] if x)
        lines.append(f"  {row['issue_id']}: {row['provider']} / {row['model']}" + (f" ({detail})" if detail else ""))
    return lines


def receipt_text(ctx: runs.RunStepContext, delivery: dict) -> str:
    """The receipt for ``delivery`` (the ``run_delivered`` payload)."""
    from hermes_cli.kanban_run_admission import peak_overlap, width_limit
    run = ctx.run
    terms = runs._loads(run["terms"]) or {}
    title = terms.get("epic_title") if isinstance(terms, dict) else None
    sha = str(delivery.get("sha") or "")
    lines = [f"Run {ctx.run_id} delivered epic {run['epic_id']}" + (f" ({title})" if title else "")
             + f" at {sha}."]
    if delivery.get("pr_url"):
        number = f" (#{delivery['pr_number']})" if delivery.get("pr_number") else ""
        lines.append(f"PR: {delivery['pr_url']}{number}, branch {delivery.get('published_ref')}.")
    else:
        lines.append(f"Published {delivery.get('published_ref')} with no PR: {delivery.get('no_pr_reason')}.")
    if delivery.get("deployed"):
        lines.append(f"Staging {delivery.get('staging_target')} runs {delivery.get('deployed_revision')}; "
                     f"deploy operation {delivery.get('operation_id')}"
                     + (f" (target operation {delivery['target_operation_id']})"
                        if delivery.get("target_operation_id") else "") + ".")
        probes = delivery.get("staging_probes") or []
        lines.append(f"Staging probes: {len(probes)}" if probes else "Staging probes: none.")
        lines.extend(_probe_line(p) for p in probes)
    else:
        lines.append(f"Not deployed: the run had no deploy grant, so it ends at the open PR. "
                     f"Should {sha[:12]} go to staging? If so, start a run with a deploy grant, "
                     "or deploy it yourself.")
    observations = delivery.get("observations") or []
    lines.append(f"Observations: {len(observations)}" if observations else "Observations: none named.")
    lines.extend(f"  {o.get('criterion_id')} ({o.get('issue_id')}), question #{o.get('question_id')}: "
                 f"\"{o.get('answer')}\"" for o in observations)
    follow_ups = delivery.get("follow_ups") or []
    lines.append(f"Follow-ups: {len(follow_ups)}" if follow_ups else "Follow-ups: none.")
    lines.extend(f"  {f.get('beads_id') or f.get('discovery_id')}: {f.get('text')}" for f in follow_ups)
    from hermes_cli.kanban_run_closeout import receipt_line
    if (cleanup := receipt_line(delivery)) is not None:
        lines.append(cleanup)
    required = ", ".join(delivery.get("required") or []) or "none"
    dropped = ", ".join(delivery.get("dropped") or [])
    lines.append(f"Required: {required}." + (f" Dropped: {dropped}." if dropped else ""))
    lines.extend(route_lines(ctx.conn, ctx.run_id))
    width = width_limit(run["terms"])
    lines.append(f"Peak overlap {peak_overlap(ctx.conn, ctx.run_id)}" + (f" of width {width}" if width else "")
                 + f"; elapsed {_elapsed(ctx.now - int(run['created_at'] or ctx.now))}.")
    return "\n".join(lines)


def send_receipt(ctx: runs.RunStepContext, delivery: dict) -> None:
    """Delivered hook: record the run's one receipt (a second call adds nothing)."""
    _, created = runs.record_message(ctx.conn, ctx.run_id, RECEIPT_KEY, receipt_text(ctx, delivery),
                                     kind=RECEIPT_KIND)
    if created:
        ctx.event("receipt_recorded", {"message_id": f"{ctx.run_id}:{RECEIPT_KEY}", "sha": delivery.get("sha")})


def install() -> None:
    from hermes_cli.kanban_run_delivery import register_delivered_hook
    register_delivered_hook(HOOK_NAME, send_receipt)


__all__ = ["RECEIPT_KEY", "RECEIPT_KIND", "install", "receipt_text", "route_lines", "send_receipt"]
