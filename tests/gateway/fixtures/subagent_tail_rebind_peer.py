"""hmy-sjz.5 wire fixture: the canonical owner's ``subagent.tail`` after the resident parent is replaced.

Authenticated TCP sockets against a real owner; children are owner-seeded registry records (no inference).
A first socket reads a live child; then the phone's socket is replaced by a second one and the resident
parent agent is rebuilt, then evicted. The tail must keep following this conversation's child, never a
foreign chat's, another profile store's, or one whose live spawn parent is another chat, and Steer / Stop
must stay pinned to the resident parent. Every reply lands in ``receipt.json``.
"""
import asyncio
import json
import os
from pathlib import Path
import sys
import traceback
import weakref


class Agent:
    pass


async def probe():
    from gateway.run import GatewayRunner
    from gateway.run_api import start_gateway_api, stop_gateway_api
    from gateway.session_ancillary import physical_target
    from gateway.session_authority import initialize_session_authority
    from gateway.session_contract import SessionRef
    from hermes_cli import web_server
    from hermes_cli.dashboard_auth.ws_tickets import mint_ticket
    from hermes_state import SessionDB
    from tests.gateway.fixtures.local_recovery_probe import rpc
    from tools.delegate_tool_child_run import _register_child
    from tools.delegate_tool_registry import _unregister_subagent
    from websockets.asyncio.client import connect

    home = Path(os.environ['HERMES_HOME'])
    (home / 'config.yaml').write_text('gateway:\n  multiplex_profiles: false\nmodel:\n  provider: custom\n  default: no-inference\n  base_url: http://127.0.0.1:1/v1\nauxiliary:\n  title_generation:\n    enabled: false\n')
    runner = GatewayRunner()
    authority = await initialize_session_authority(runner, profile_id=str(home), instance_id='tail-rebind')
    api = await start_gateway_api(runner)
    web_server.app.state.auth_required = True
    foreign_home = home / 'foreign-profile'
    foreign_home.mkdir()
    foreign_db = SessionDB(db_path=foreign_home / 'state.db')

    def socket():
        ticket = mint_ticket(user_id='owner', provider='fixture')
        return connect(api.api_origin.replace('http:', 'ws:') + '/api/ws?ticket=' + ticket)

    def agent(session_id, db):
        a = Agent()
        a.session_id, a._session_db = session_id, db
        return a

    receipt, names = {}, []
    try:
        async with socket() as first:
            sid = (await rpc(first, 'session.create', request_id='tail-parent', source='gui', toolsets=[]))['result']['session_id']
            other = (await rpc(first, 'session.create', request_id='tail-other', source='gui', toolsets=[]))['result']['session_id']
            live, ref = authority.sessions[sid], SessionRef(str(home), sid)
            target = physical_target(authority, ref)
            other_target = physical_target(authority, SessionRef(str(home), other))
            parent, other_parent = agent(target, authority.db), agent(other_target, authority.db)
            with runner._agent_cache_lock:
                runner._agent_cache[live.route] = (parent, 'fixture')
            children = {}
            for name, spawner, db in (('owned', parent, authority.db), ('foreign_chat', other_parent, authority.db),
                                      ('foreign_profile', agent(target, foreign_db), foreign_db),
                                      ('forged', other_parent, authority.db)):
                child = Agent()
                child._subagent_id, child._session_db = name, db
                child._delegate_parent_ref = weakref.ref(spawner)
                child._parent_session_id = target if name == 'forged' else spawner.session_id
                child.steer = lambda text: True
                child._live_transcript_path = home / (name + '.log')
                child._live_transcript_path.write_text(f'00:00:01 tool     | -> terminal({{}})\n{name.upper()}_TAIL\n')
                _register_child(child, spawner, name + '-goal', owner_session_id=None, owner_transport=None,
                                owner_session_record=None)
                children[name] = child
                names.append(name)

            async def snapshot(ws, label):
                rows = (await rpc(ws, 'subagent.list', session_id=sid)).get('result', {}).get('subagents', [])
                tails = {}
                for name in names + ['missing']:
                    reply = await rpc(ws, 'subagent.tail', session_id=sid, subagent_id=name)
                    tails[name] = reply.get('result', reply.get('error'))
                steer = await rpc(ws, 'subagent.steer', session_id=sid, subagent_id='owned', text='x')
                stop = await rpc(ws, 'subagent.interrupt', session_id=sid, subagent_id='owned')
                receipt[label] = {'list': sorted(r['subagent_id'] for r in rows), 'tail': tails,
                                  'steer': steer.get('result', steer.get('error')),
                                  'interrupt': stop.get('result', stop.get('error'))}

            await snapshot(first, 'resident')
        # The phone's socket is replaced and the resident parent rebuilt (a /model, policy refresh or
        # boundary eviction); the children keep running under the old object.
        async with socket() as second:
            await rpc(second, 'session.resume', session_id=sid)
            with runner._agent_cache_lock:
                runner._agent_cache[live.route] = (agent(target, authority.db), 'rebuilt')
            await snapshot(second, 'rebuilt')
            with runner._agent_cache_lock:
                runner._agent_cache.pop(live.route, None)
            del parent
            await snapshot(second, 'evicted')
            receipt['foreign_session'] = (await rpc(second, 'subagent.tail', session_id=other,
                                                    subagent_id='owned')).get('result')
            receipt['foreign_profile_param'] = (await rpc(second, 'subagent.tail', session_id=sid, subagent_id='owned',
                                                          profile='foreign')).get('error')
        receipt['ok'] = True
    finally:
        for name in names:
            _unregister_subagent(name)
        foreign_db.close()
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
