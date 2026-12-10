"""Authenticated owner fixture: ``/epic start`` proposes a run for the chat (hermes-agent-dkt.41).

Real gateway runner, session authority and ticketed WebSocket under a temp HERMES_HOME, an isolated
board under a temp HERMES_KANBAN_HOME, and a disposable Beads repository (``EPIC_START_REPO``,
``EPIC_START_EPIC``). ``/epic start`` goes through the real ``slash.exec`` verb; then the chat's agent
revises that proposal and confirms it through the real tool dispatch, one turn each. Every reply
lands in ``receipt.json``.
"""
import asyncio
import json
import os
from pathlib import Path
import re
import sys
import traceback


async def probe():
    from gateway.run import GatewayRunner
    from gateway.session_ancillary import physical_target
    from gateway.session_authority import initialize_session_authority
    from gateway.run_api import start_gateway_api, stop_gateway_api
    from gateway.session_contract import SessionRef
    from hermes_cli import kanban_db as kb, kanban_db_connect as kbc, web_server
    from hermes_cli.dashboard_auth.ws_tickets import mint_ticket
    from tests.gateway.fixtures.local_recovery_probe import rpc
    from websockets.asyncio.client import connect
    import model_tools
    import tools.epic_run_start_tool

    home = Path(os.environ['HERMES_HOME'])
    repo, epic = os.environ['EPIC_START_REPO'], os.environ['EPIC_START_EPIC']
    (home / 'config.yaml').write_text('gateway:\n  multiplex_profiles: false\nmodel:\n  provider: custom\n  default: no-inference\n  base_url: http://127.0.0.1:1/v1\nauxiliary:\n  title_generation:\n    enabled: false\n')
    from tests._fixtures.epic_routes import append_codex_route
    append_codex_route(home / 'config.yaml')  # the default route must be approved and qualified
    runner = GatewayRunner()
    authority = await initialize_session_authority(runner, profile_id=str(home), instance_id='epic-start')
    api = await start_gateway_api(runner)
    web_server.app.state.auth_required = True
    receipt = {}

    async def call(ws, method, **params):
        reply = await rpc(ws, method, **params)
        return reply.get('result', reply.get('error'))

    def agent(name, args, session_id, turn):
        return json.loads(model_tools.handle_function_call(name, args, task_id='chat', session_id=session_id,
                                                           turn_id=turn))

    try:
        ticket = mint_ticket(user_id='owner', provider='fixture')
        async with connect(api.api_origin.replace('http:', 'ws:') + '/api/ws?ticket=' + ticket) as ws:
            chat = (await rpc(ws, 'session.create', request_id='epic-start', source='gui', toolsets=[]))['result']['session_id']
            target = physical_target(authority, SessionRef(str(home), chat))
            kb.init_db()
            from tests._fixtures.epic_routes import qualify_codex
            with kbc.connect_closing() as _qc:
                qualify_codex(_qc)
            receipt['start'] = await call(ws, 'slash.exec', session_id=chat, command=f'/epic start {epic} {repo}')
            short = re.search(r'Digest: ([0-9a-f]{12})\.', receipt['start']['output']).group(1)
            receipt['target'] = target
            # The person: "route codex, probe each criterion with the tests". The agent revises it.
            first = agent('epic_run_confirm', {'digest': short}, target, 'turn-1')
            receipt['early_confirm'] = first
            seen = agent('epic_run_propose', {'revise': short}, target, 'turn-1')
            criteria = {r['issue_id']: [{'criterion': c['text'], 'probe': {
                'check': 'tests pass', 'expected': 'exit 0', 'where': 'checkout'}} for c in r['criteria']]
                for r in seen['proposal']['required']}
            receipt['revised'] = agent('epic_run_propose', {
                'revise': seen['digest'], 'criteria': criteria, 'change_dir': 'openspec/changes/fold-composer',
                'default_route': {'provider': 'openai-codex', 'model': 'gpt-5.5'}}, target, 'turn-1')
            # The person: "yes". A later turn.
            receipt['confirmed'] = agent('epic_run_confirm', {'digest': receipt['revised']['short_digest']},
                                         target, 'turn-2')
            with kbc.connect_closing() as conn:
                receipt['runs'] = [dict(r) for r in conn.execute('SELECT id, epic_id, origin FROM epic_runs')]
            receipt['status'] = await call(ws, 'slash.exec', session_id=chat, command='/epic status')
    finally:
        await stop_gateway_api(api)
    (home / 'receipt.json').write_text(json.dumps(receipt, default=str))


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
