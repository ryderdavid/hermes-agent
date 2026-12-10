"""Authenticated owner fixture: a chat's viewer reads the Kanban cards that chat launched (``kanban.threads``,
``kanban.thread.transcript``; hmy-sjz.4).

Real gateway runner, session authority and ticketed WebSocket under a temp HERMES_HOME, with isolated
boards under a temp HERMES_KANBAN_HOME (never a user's board). Cards are created through the real
``kanban_create`` handler the way the tool dispatcher runs it for a chat's agent; runs and admissions are
written the way the dispatcher and the owner write them. Every reply lands in ``receipt.json``.
"""
import asyncio
import json
import os
from pathlib import Path
import sys
import traceback


def create(chat, **args):
    from tools import kanban_tools as kt
    kw = {'session_id': chat} if chat else {}
    result = json.loads(kt._handle_create({'title': 'card', 'assignee': 'default', **args}, **kw))
    assert result.get('ok'), result
    return result['task_id']


def start_run(task_id, *, board=None, admitted_db=None, worker=None, status='running'):
    """A dispatcher claim (``task_runs`` row, task running) plus, optionally, the owner's admission."""
    from hermes_cli import kanban_db as kb, kanban_db_connect as kbc
    with kbc.connect_closing(board=board) as conn, kb.write_txn(conn):
        run = conn.execute("INSERT INTO task_runs (task_id, status, started_at, claim_lock) VALUES (?, ?, 100, 'lock')",
                           (task_id, status)).lastrowid
        conn.execute("UPDATE tasks SET status='running', current_run_id=?, claim_lock='lock', started_at=100 "
                     "WHERE id=?", (run, task_id))
        if admitted_db:
            kb._append_event(conn, task_id, 'owner_admitted', {'db': admitted_db, 'session_id': worker,
                                                               'request_id': 'kanban:x'}, run_id=run)
    return run


def end_run(task_id, run, *, outcome, summary, task_status):
    from hermes_cli import kanban_db as kb, kanban_db_connect as kbc
    with kbc.connect_closing() as conn, kb.write_txn(conn):
        conn.execute('UPDATE task_runs SET status=?, outcome=?, summary=?, ended_at=200 WHERE id=?',
                     (outcome, outcome, summary, run))
        conn.execute('UPDATE tasks SET status=?, current_run_id=NULL WHERE id=?', (task_status, task_id))


def note(task_id, run, text):
    from hermes_cli import kanban_db as kb, kanban_db_connect as kbc
    with kbc.connect_closing() as conn, kb.write_txn(conn):
        kb._append_event(conn, task_id, 'heartbeat', {'note': text}, run_id=run)


async def probe():
    from gateway.run import GatewayRunner
    from gateway.session_ancillary import physical_target
    from gateway.session_authority import initialize_session_authority
    from gateway.run_api import start_gateway_api, stop_gateway_api
    from gateway.session_contract import SessionRef
    from hermes_cli import kanban_db as kb, kanban_db_connect as kbc, web_server
    from hermes_cli.kanban_db_boards import create_board
    from hermes_cli.dashboard_auth.ws_tickets import mint_ticket
    from tests.gateway.fixtures.local_recovery_probe import rpc
    from websockets.asyncio.client import connect

    home = Path(os.environ['HERMES_HOME'])
    (home / 'config.yaml').write_text('gateway:\n  multiplex_profiles: false\nmodel:\n  provider: custom\n  default: no-inference\n  base_url: http://127.0.0.1:1/v1\nauxiliary:\n  title_generation:\n    enabled: false\n')
    runner = GatewayRunner()
    authority = await initialize_session_authority(runner, profile_id=str(home), instance_id='kanban-threads')
    api = await start_gateway_api(runner)
    web_server.app.state.auth_required = True
    receipt = {}

    def socket(actor):
        ticket = mint_ticket(user_id=actor, provider='fixture')
        return connect(api.api_origin.replace('http:', 'ws:') + '/api/ws?ticket=' + ticket)

    async def call(ws, method, **params):
        reply = await rpc(ws, method, **params)
        return reply.get('result', reply.get('error'))

    try:
        async with socket('owner') as ws:
            chat = (await rpc(ws, 'session.create', request_id='kanban-chat', source='gui', toolsets=[]))['result']['session_id']
            other = (await rpc(ws, 'session.create', request_id='kanban-other', source='gui', toolsets=[]))['result']['session_id']
            target = physical_target(authority, SessionRef(str(home), chat))
            other_target = physical_target(authority, SessionRef(str(home), other))
            receipt['empty'] = await call(ws, 'kanban.threads', session_id=chat)

            kb.init_db()
            create_board('side')
            db_path = str(authority.db.db_path)
            secret = 'OPENAI_API_KEY=sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789abcd'
            # This chat's cards: running (with a worker transcript), blocked, queued, and one on another board.
            running = create(target, title='Verify folded keyboard layout', body='BODY_PRIVATE',
                             workspace_kind='dir', workspace_path='/tmp/WORKSPACE_PRIVATE')
            authority.db.create_session('worker-a', source='kanban')
            authority.db.append_message('worker-a', role='user', content='WORKER_PROMPT_PRIVATE work kanban task')
            authority.db.append_message('worker-a', role='assistant', content='The composer actions fit at cover-screen width.')
            authority.db.append_message('worker-a', role='tool', content='TOOL_OUTPUT_PRIVATE', tool_call_id='t1')
            authority.db.append_message('worker-a', role='assistant', content=f'Testing Back with a draft. {secret}')
            first_run = start_run(running, admitted_db=db_path, worker='worker-old')
            end_run(running, first_run, outcome='crashed', summary='Run 1 interrupted', task_status='ready')
            current_run = start_run(running, admitted_db=db_path, worker='worker-a')
            note(running, current_run, 'Folded layout clears the nav bar.')
            blocked = create(target, title='Verify taskbar clearance')
            with kbc.connect_closing() as conn:
                kb.block_task(conn, blocked, reason='Needs an unfolded-device check', kind='needs_input')
            queued = create(target, title=f'Check landscape composer {secret}')
            side = create(target, title='Side board card', board='side')
            # Retried creation of the same card: one row however often it is replayed.
            retried = create(target, title='Retried card', idempotency_key='retry-1')
            assert create(target, title='Retried card', idempotency_key='retry-1') == retried

            # Not this chat's: another chat's card, one the model forged towards this chat, a legacy
            # card whose board column names this chat, a cross-profile link, and a run another owner admitted.
            foreign = create(other_target, title='FOREIGN_PRIVATE card')
            foreign_run = start_run(foreign, admitted_db=db_path, worker='worker-a')
            forged = create(other_target, title='FORGED_PRIVATE card', session_id=target)
            with kbc.connect_closing() as conn:
                legacy = kb.create_task(conn, title='LEGACY_PRIVATE card', assignee='default', session_id=target)
                with kb.write_txn(conn):
                    kb._append_event(conn, legacy, 'chat_origin', {'session_id': target, 'home': '/another/profile'})
            elsewhere = create(target, title='Admitted elsewhere')
            start_run(elsewhere, admitted_db='/another/profile/state.db', worker='worker-a')
            receipt['ids'] = {'running': running, 'blocked': blocked, 'queued': queued, 'side': side,
                              'retried': retried, 'foreign': foreign, 'forged': forged, 'legacy': legacy,
                              'elsewhere': elsewhere, 'current_run': current_run, 'first_run': first_run,
                              'foreign_run': foreign_run}

            receipt['list'] = await call(ws, 'kanban.threads', session_id=chat)
            receipt['list_again'] = await call(ws, 'kanban.threads', session_id=chat)
            receipt['other_list'] = await call(ws, 'kanban.threads', session_id=other)
            page1 = receipt['page1'] = await call(ws, 'kanban.threads', session_id=chat, limit=2)
            receipt['page2'] = await call(ws, 'kanban.threads', session_id=chat, limit=2, cursor=page1['next_cursor'])

            async def transcript(**params):
                return await call(ws, 'kanban.thread.transcript', session_id=chat, **params)
            receipt['transcript'] = await transcript(board='default', task_id=running)
            receipt['transcript_old_run'] = await transcript(board='default', task_id=running, run_id=first_run)
            receipt['transcript_blocked'] = await transcript(board='default', task_id=blocked)
            receipt['transcript_foreign'] = await transcript(board='default', task_id=foreign)
            receipt['transcript_forged'] = await transcript(board='default', task_id=forged)
            receipt['transcript_legacy'] = await transcript(board='default', task_id=legacy)
            receipt['transcript_wrong_board'] = await transcript(board='side', task_id=running)
            receipt['transcript_foreign_run'] = await transcript(board='default', task_id=running, run_id=foreign_run)
            receipt['transcript_elsewhere'] = await transcript(board='default', task_id=elsewhere)
            receipt['transcript_unknown_board'] = await transcript(board='nope', task_id=running)

            receipt['bad_limit'] = await call(ws, 'kanban.threads', session_id=chat, limit=0)
            receipt['bad_cursor'] = await call(ws, 'kanban.threads', session_id=chat, cursor='junk!')
            receipt['unknown_key'] = await call(ws, 'kanban.threads', session_id=chat, task_id=running)
            receipt['unknown_session'] = await call(ws, 'kanban.threads', session_id='no-such-session')
            receipt['foreign_profile'] = await call(ws, 'kanban.threads', session_id=chat, profile='foreign')
            receipt['steer'] = await call(ws, 'kanban.thread.steer', session_id=chat, task_id=running)
    finally:
        await stop_gateway_api(api)
    (home / 'receipt.json').write_text(json.dumps(receipt))


if __name__ == '__main__':
    status = 0
    try:
        asyncio.run(probe())
    except BaseException:
        traceback.print_exc()
        status = 1
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(status)
