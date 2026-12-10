"""API-server session chat owns its epic run (hermes-agent-dkt.53): ``/epic`` runs the command, and a run
message reaches the chat with no viewer connected, once across a restart.

Real gateway runner, session authority and API server adapter under a temp HERMES_HOME, isolated boards
under a temp HERMES_KANBAN_HOME, a loopback model peer that counts model calls. ``EPIC_PHASE=first``
creates the API session, has one ordinary model turn in it (which mounts it, as in 7.1), starts a run
from it, types ``/epic status`` over both session-chat routes, records the receipt and delivers it with
nobody viewing, dying before the acknowledgement. ``EPIC_PHASE=restart`` is the next gateway process on
the same home: it delivers again, then attaches a WebSocket viewer and delivers a second message. Every
observation lands in ``receipt-<phase>.json``.
"""
import asyncio
import json
import os
from pathlib import Path
import sys
import threading
import traceback
from http.server import ThreadingHTTPServer

from shared_authority_peer import ModelPeer

CHAT = 'epic-api-chat'
RECEIPT = 'Run delivered: PR #7, staging revision abc123, 2 of 2 probes passed.'


def _rows(authority, message_id):
    target = authority.db.get_compression_tip(CHAT) or CHAT
    return [m for m in authority.db.get_messages(target)
            if (m.get('display_metadata') or {}).get('epic_run_message') == message_id]


async def _deliver(runner):
    from gateway.epic_run_chat import deliver_platform_run_messages, deliver_run_messages
    return [await asyncio.to_thread(deliver_run_messages, runner), await deliver_platform_run_messages(runner)]


async def probe(peer, phase):
    import aiohttp
    import websockets
    from gateway.config import Platform, PlatformConfig
    from gateway.platforms.api_server import APIServerAdapter
    from gateway.run import GatewayRunner
    from gateway.run_api import start_gateway_api, stop_gateway_api
    from gateway.session_authority import initialize_session_authority
    from hermes_cli import kanban_db as kb, kanban_db_connect as kbc, kanban_epic_runs as runs
    from hermes_cli import kanban_epic_run_chat as chat, web_server

    home = Path(os.environ['HERMES_HOME'])
    runner = GatewayRunner()
    authority = await initialize_session_authority(runner, profile_id=str(home), instance_id=f'epic-api-{phase}')
    adapter = APIServerAdapter(PlatformConfig(enabled=True, extra={'key': 'epic-api-probe-secret', 'port': 0}))
    adapter.gateway_runner = runner
    adapter.set_message_handler(runner._handle_message)
    runner.adapters[Platform.API_SERVER] = adapter
    assert await adapter.connect()
    api = f'http://127.0.0.1:{adapter._site._server.sockets[0].getsockname()[1]}'
    handle = await start_gateway_api(runner)
    headers = {'Authorization': 'Bearer epic-api-probe-secret'}
    receipt = {}
    kb.init_db()
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as client:
            async def session_chat(text, *, stream=False, **extra):
                url = f'{api}/api/sessions/{CHAT}/chat' + ('/stream' if stream else '')
                async with client.post(url, json={'message': text, **extra}, headers=headers) as response:
                    body = await response.text()
                    assert response.status == 200, body
                    return body if stream else json.loads(body)

            if phase == 'first':
                async with client.post(f'{api}/api/sessions', json={'id': CHAT}, headers=headers) as response:
                    assert response.status in (200, 201), await response.text()
                receipt['plain'] = await session_chat('hello there')  # an ordinary turn: the model answers
                with kbc.connect_closing() as conn:
                    run_id = runs.create_run(conn, epic_id='bd-epic', terms={'width_limit': 2},
                                             origin={'session_id': CHAT, 'home': str(home)})
                    with kb.write_txn(conn):
                        conn.execute("INSERT INTO epic_run_requirements (run_id, issue_id, title, created_at, "
                                     "updated_at) VALUES (?, 'bd-1', 'Add /hello', 1, 1)", (run_id,))
                receipt['run_id'] = run_id
                calls = len(peer.requests)
                receipt['status'] = await session_chat('/epic status')
                receipt['status_stream'] = await session_chat('/epic status', stream=True)
                receipt['peer_pause'] = await session_chat('/epic pause', author={'kind': 'bot', 'id': 'peer-1',
                                                                                  'name': 'Peer'})
                receipt['model_calls_for_epic'] = len(peer.requests) - calls
                with kbc.connect_closing() as conn:
                    receipt['status_after_peer_pause'] = runs.get_run(conn, run_id)['status']
                    with kb.write_txn(conn):
                        message_id, _ = runs.record_message(conn, run_id, 'receipt', RECEIPT, kind='receipt')
                receipt['message_id'] = message_id
                live = authority.sessions.get(CHAT)
                receipt['viewers'] = len(live.subscribers) if live is not None else 0
                chat.mark_delivered = lambda conn, message_id: False  # the gateway dies before the ack
                receipt['delivered'] = await _deliver(runner)
                receipt['rows'] = _rows(authority, message_id)
                with kbc.connect_closing() as conn:
                    receipt['pending'] = [m['message_id'] for m in chat.undelivered_messages(conn, str(home))]
            else:
                first = json.loads((home / 'receipt-first.json').read_text())
                message_id = first['message_id']
                receipt['delivered'] = await _deliver(runner)
                receipt['delivered_again'] = await _deliver(runner)
                receipt['rows'] = _rows(authority, message_id)
                async with client.get(f'{api}/api/sessions/{CHAT}/messages', headers=headers) as response:
                    shown = (await response.json())
                receipt['http_messages'] = shown
                with kbc.connect_closing() as conn:
                    receipt['row'] = dict(conn.execute(
                        "SELECT status, attempts, delivered_at FROM epic_run_messages WHERE message_id = ?",
                        (message_id,)).fetchone())

                # A viewer attached: the next message is a keyed frame, and the transcript is untouched.
                port = handle.socket.getsockname()[1]
                async with websockets.connect(f'ws://127.0.0.1:{port}/api/ws?token={web_server._SESSION_TOKEN}') as ws:
                    async def until(predicate):
                        async with asyncio.timeout(30):
                            while True:
                                frame = json.loads(await ws.recv())
                                if predicate(frame):
                                    return frame
                    await until(lambda f: f.get('params', {}).get('type') == 'gateway.ready')
                    await ws.send(json.dumps({'jsonrpc': '2.0', 'id': 1, 'method': 'session.resume',
                                              'params': {'session_id': CHAT}}))
                    resumed = await until(lambda f: f.get('id') == 1)
                    assert 'result' in resumed, resumed
                    with kbc.connect_closing() as conn, kb.write_txn(conn):
                        blocker_id, _ = runs.record_message(conn, first['run_id'], 'blocker:1',
                                                            'Run is waiting on parked bd-1.', kind='blocker')
                    receipt['viewer_delivered'] = await _deliver(runner)
                    frame = await until(lambda f: f.get('params', {}).get('type') == 'notification.show')
                    receipt['viewer_frame'] = frame['params']['payload']
                    receipt['viewer_rows'] = _rows(authority, blocker_id)
                    receipt['blocker_id'] = blocker_id
    finally:
        await stop_gateway_api(handle)
        await adapter.disconnect()
    (home / f'receipt-{phase}.json').write_text(json.dumps(receipt, default=str))


if __name__ == '__main__':
    peer = ThreadingHTTPServer(('127.0.0.1', 0), ModelPeer)
    peer.requests, peer.metadata_requests = [], []
    peer.blocked, peer.release = threading.Event(), threading.Event()
    threading.Thread(target=peer.serve_forever, daemon=True).start()
    base = f'http://127.0.0.1:{peer.server_port}/v1'
    os.environ.update(OPENAI_API_KEY='loopback-only', OPENAI_BASE_URL=base)
    Path(os.environ['HERMES_HOME'], 'config.yaml').write_text(
        f'gateway:\n  multiplex_profiles: false\n'
        f'model:\n  default: local-wire-stub\n  provider: custom\n  base_url: {base}\n'
        f'auxiliary:\n  title_generation:\n    enabled: false\nterminal:\n  cwd: {os.environ["HERMES_HOME"]}\n')
    code = 0
    try:
        asyncio.run(probe(peer, os.environ['EPIC_PHASE']))
    except BaseException:
        traceback.print_exc()
        code = 1
    finally:
        peer.shutdown()
        peer.server_close()
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code)
