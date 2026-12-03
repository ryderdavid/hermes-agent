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


__all__ = ["RECEIPT_KEY", "RECEIPT_KIND", "install", "receipt_text", "send_receipt"]
