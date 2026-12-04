"""An ``unknown`` turn nobody is waiting on settles as interrupted (#134889 GW-10, #139532).

A turn lost across an owner restart is fenced ``unknown`` and pauses its session's FIFO, because
only the person who sent it knows whether to resend it. An automation delivery has no such person:
a cron run (``CRON_PRINCIPAL_ID``), a process completion or heartbeat (``automation:<route>``,
``local_automation_v1``, a native envelope's ``automation`` block) or a webhook delivery
(``webhook_delivery``) or a Kanban card attempt (``kanban_card_v1``, set by the dispatcher). Pausing on it stalls every message queued behind it until an operator
notices (a Bot Chat sat ten hours behind one).

Such a row settles through the same fenced resolution a person's Discard uses
(``resolve_unknown_session_input``): terminal ``interrupted``, never requeued or replayed, with a
Hermes transcript notice committed in the same transaction. No second recovery store.
"""
from __future__ import annotations

import logging

from hermes_state_keys import CRON_PRINCIPAL_ID

logger = logging.getLogger(__name__)


def is_unattended(row) -> bool:
    """True for an admission no person submitted (so nobody can be asked to resend it)."""
    principal = row.get('principal_id') or ''
    if principal == CRON_PRINCIPAL_ID or principal.startswith('automation:'):
        return True
    payload = row.get('payload') or {}
    native = payload.get('native_text_v1') or {}
    # A webhook delivery: the provider already got its 202 and nobody can be asked to resend it.
    # A Kanban card attempt (#134889 KB-8): the dispatcher's marker, committed only by
    # ``SessionAuthority.submit(_kanban_card=...)``; a card row main minted without it still pauses.
    return ('local_automation_v1' in payload or 'kanban_card_v1' in payload
            or 'automation' in native or 'webhook_delivery' in native)


def _unattended_unknown(rows):
    return [row for row in rows if row['status'] == 'unknown' and is_unattended(row)]


def _captured_restart() -> tuple[str, str]:
    """``(restart_id, cause)`` for this owner life, captured where the owner knows it restarted.

    One gateway process life is one restart: every card it finds lost at boot carries the same
    ID, so one restart counts once however many cards it interrupted. The cause names the owner
    restart and, when the lifecycle ledger recorded it at boot, how the previous life ended."""
    import os
    import socket

    import psutil
    from hermes_cli.process_identity import worker_birth
    restart_id = f"restart:{socket.gethostname()}:{os.getpid()}:{worker_birth(psutil.Process())}"
    cause = 'owner_restart'
    try:
        from gateway.lifecycle_ledger import _read_json, get_lifecycle_sentinel_path
        sentinel = _read_json(get_lifecycle_sentinel_path()) or {}
        if sentinel.get('pid') == os.getpid() and sentinel.get('prior_unclean_exit'):
            cause += ': previous life ended uncleanly' + (' (suspected OOM)' if sentinel.get('prior_suspected_oom') else '')
    except Exception:
        logger.debug('lifecycle ledger unreadable for the restart cause', exc_info=True)
    return restart_id, cause


def _record_card_restart(db, row, restart) -> None:
    """A Kanban card attempt this owner admitted was lost across its restart and is about to settle
    ``interrupted``: record the captured restart cause on that attempt's run (beads-epic-runner
    durability decision 1). Best effort: without it the attempt is charged, never freed."""
    card = (row.get('payload') or {}).get('kanban_card_v1')
    if not isinstance(card, dict):
        return
    import json

    from hermes_cli.kanban_interruptions import record_owner_restart
    from hermes_state_runtime import RuntimeStoreError
    try:
        try:
            from hermes_state_local import local_receipt
            board_db = json.loads((local_receipt(db, row['target_session_id']).get('policy') or {})
                                  .get('kanban_json') or '{}').get('db')
        except (RuntimeStoreError, ValueError, AttributeError):
            board_db = None
        if not board_db:
            from hermes_cli import kanban_db as kb
            board_db = kb.kanban_db_path(board=card.get('board'))
        restart_id, cause = restart
        record_owner_restart(board_db, card, restart_id=restart_id, cause=cause,
                             session_id=row['target_session_id'], request_id=row['request_id'])
    except Exception:
        logger.warning('Restart cause for card %s not recorded', card.get('task_id'), exc_info=True)


def settle_recovered_unattended(db, epoch) -> int:
    """Boot recovery, right after ``recover_session_inputs`` fenced lost turns ``unknown`` and before
    any FIFO is scheduled: settle every unattended one. Synchronous; runs off the owner loop.

    A Kanban card attempt settled here was lost across THIS owner's restart, so the owner first
    records the captured restart cause on its run (``_record_card_restart``)."""
    from agent.turn_failure_copy import AUTOMATION_INTERRUPTED_NOTICE
    from gateway.session_ingress_media import release_admission_media
    from gateway.session_results import close_discarded_turn
    from hermes_state_runtime import RuntimeStoreError, _row, resolve_unknown_session_input
    with db._read_ctx() as conn:
        rows = [_row(r) for r in conn.execute(
            "SELECT * FROM session_admissions WHERE status='unknown' ORDER BY seq").fetchall()]
    settled = 0
    restart = None
    for row in _unattended_unknown(rows):
        if 'kanban_card_v1' in (row.get('payload') or {}):
            # Captured BEFORE the admission settles, so no sweep can book the attempt in between
            # (settled but uncaptured reads as a charged failure; captured but unsettled is held).
            if restart is None:
                try:
                    restart = _captured_restart()
                except Exception:
                    logger.warning('Owner restart identity unavailable; card restarts not recorded', exc_info=True)
                    restart = False
            if restart:
                _record_card_restart(db, row, restart)
        try:
            resolve_unknown_session_input(
                db, epoch=epoch, admission_id=row['admission_id'], generation=row['generation'],
                _terminal_write=lambda conn, lost: close_discarded_turn(db, conn, lost, AUTOMATION_INTERRUPTED_NOTICE))
        except RuntimeStoreError as exc:
            logger.warning('Lost automation admission %s left unknown: %s', row['admission_id'], exc.reason)
            continue
        release_admission_media(db, row['admission_id'])
        settled += 1
        logger.info('Lost automation admission %s on session %s settled interrupted (not replayed)',
                    row['admission_id'], row['target_session_id'])
    return settled


async def settle_unattended_unknown(authority, ref) -> bool:
    """The drain found an ``unknown`` head (fenced in this owner, e.g. a lost managed worker):
    settle the unattended ones through the owner's resolution. True when any settled, so the
    drain re-reads its FIFO instead of pausing; a person's ``unknown`` row still pauses it."""
    import asyncio

    from agent.turn_failure_copy import AUTOMATION_INTERRUPTED_NOTICE
    from hermes_state_runtime import RuntimeStoreError, list_session_admissions
    rows = await asyncio.to_thread(list_session_admissions, authority.db, session_id=ref.session_id)
    settled = False
    for row in _unattended_unknown(rows):
        try:
            await authority.resolve_unknown_as_owner(ref, row['admission_id'], row['generation'],
                                                     notice=AUTOMATION_INTERRUPTED_NOTICE)
        except RuntimeStoreError as exc:
            logger.warning('Lost automation admission %s left unknown: %s', row['admission_id'], exc.reason)
            continue
        settled = True
    return settled
