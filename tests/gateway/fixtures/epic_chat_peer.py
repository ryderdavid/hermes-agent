"""Authenticated owner fixture: the chat that started an epic run controls it (hermes-agent-dkt.26).

Real gateway runner, session authority and ticketed WebSocket under a temp HERMES_HOME, with isolated
boards under a temp HERMES_KANBAN_HOME. The run's origin names the chat's stored session and the
profile home through a symlink (as a kickoff may spell it); its card must still reach that chat's
Threads. ``/epic`` goes through the real ``slash.exec`` verb. Every reply lands in ``receipt.json``.
"""
import asyncio
import json
import os
from pathlib import Path
import sys
import traceback


async def probe():
    from gateway.run import GatewayRunner
    from gateway.session_ancillary import physical_target
    from gateway.session_authority import initialize_session_authority
    from gateway.run_api import start_gateway_api, stop_gateway_api
    from gateway.session_contract import SessionRef
    from hermes_cli import kanban_db as kb, kanban_db_connect as kbc, kanban_epic_runs as runs, web_server
    from hermes_cli import kanban_run_admission as adm, kanban_run_cards as rc
    from hermes_cli.dashboard_auth.ws_tickets import mint_ticket
    from tests.gateway.fixtures.local_recovery_probe import rpc
    from websockets.asyncio.client import connect

    home = Path(os.environ['HERMES_HOME'])
    (home / 'config.yaml').write_text('gateway:\n  multiplex_profiles: false\nmodel:\n  provider: custom\n  default: no-inference\n  base_url: http://127.0.0.1:1/v1\nauxiliary:\n  title_generation:\n    enabled: false\n')
    alias = home.parent / 'profile-link'
    alias.symlink_to(home, target_is_directory=True)
    runner = GatewayRunner()
    authority = await initialize_session_authority(runner, profile_id=str(home), instance_id='epic-chat')
    api = await start_gateway_api(runner)
    web_server.app.state.auth_required = True
    receipt = {}

    async def call(ws, method, **params):
        reply = await rpc(ws, method, **params)
        return reply.get('result', reply.get('error'))

    try:
        ticket = mint_ticket(user_id='owner', provider='fixture')
        async with connect(api.api_origin.replace('http:', 'ws:') + '/api/ws?ticket=' + ticket) as ws:
            chat = (await rpc(ws, 'session.create', request_id='epic-chat', source='gui', toolsets=[]))['result']['session_id']
            other = (await rpc(ws, 'session.create', request_id='epic-other', source='gui', toolsets=[]))['result']['session_id']
            target = physical_target(authority, SessionRef(str(home), chat))
            kb.init_db()
            with kbc.connect_closing() as conn:
                run_id = runs.create_run(conn, epic_id='bd-epic', terms={'width_limit': 2},
                                         origin={'session_id': target, 'home': str(alias)})
                with kb.write_txn(conn):
                    conn.execute("INSERT INTO epic_run_requirements (run_id, issue_id, title, created_at, updated_at) "
                                 "VALUES (?, 'bd-1', 'Fold the composer', 1, 1)", (run_id,))
                adm.set_requirement_scope(conn, run_id, 'bd-1', ['src/composer'])
                card = rc.create_run_card(conn, run_id=run_id, issue_id='bd-1', title='Fold the composer',
                                          assignee='default')
            receipt['ids'] = {'run': run_id, 'card': card}
            receipt['threads'] = await call(ws, 'kanban.threads', session_id=chat)
            receipt['other_threads'] = await call(ws, 'kanban.threads', session_id=other)

            async def epic(session_id, args):
                return await call(ws, 'slash.exec', session_id=session_id, command='/epic ' + args)
            receipt['status'] = await epic(chat, 'status')
            receipt['other_pause'] = await epic(other, 'pause')
            receipt['pause'] = await epic(chat, 'pause')
            with kbc.connect_closing() as conn:
                receipt['paused_status'] = runs.get_run(conn, run_id)['status']
                receipt['paused_claim'] = kb.claim_task(conn, card) is not None
            receipt['resume'] = await epic(chat, 'resume')
            with kbc.connect_closing() as conn:
                receipt['resumed_status'] = runs.get_run(conn, run_id)['status']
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
