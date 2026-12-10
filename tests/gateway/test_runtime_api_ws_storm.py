"""Real-TCP reconnect storm against the gateway listener's /api/ws (hermes-agent-7z9).

One peer opens far more sockets than its cap, holding some and dropping the rest, the way the phone
did on 2026-12-08. The listener must refuse the excess at the upgrade (no handler, no transport), keep
its live sockets bounded, release every slot when the sockets close, and still serve the peer once
the storm ends.
"""

import asyncio
import json

import pytest
from websockets.asyncio.client import connect
from websockets.exceptions import InvalidStatus


@pytest.mark.asyncio
async def test_listener_bounds_a_one_peer_storm_and_serves_after_it(tmp_path):
    from gateway.config import GatewayConfig
    from gateway.run import GatewayRunner
    from gateway.run_api import start_gateway_api, stop_gateway_api
    from hermes_cli import web_server as web
    from tui_gateway import server
    from tui_gateway import ws_admission as adm

    cap = 4
    # The test client dials from 127.0.0.1, so the loopback limits are the ones under test.
    adm.reset_admission(adm.WSPeerLimits(loopback_max_sockets=cap, loopback_max_accepts=0))
    runner = GatewayRunner(GatewayConfig(sessions_dir=tmp_path / "gateway-sessions"))
    handle = await start_gateway_api(runner)
    url = handle.api_origin.replace("http:", "ws:") + "/api/ws?token=" + web._SESSION_TOKEN
    held = []
    try:
        baseline = len(server._live_transports)
        for _ in range(cap):
            sock = await connect(url)
            await asyncio.wait_for(sock.recv(), 10)  # gateway.ready
            held.append(sock)
        assert len(server._live_transports) - baseline == cap

        async def one_attempt():
            try:
                async with connect(url, open_timeout=10):
                    return "accepted"
            except InvalidStatus as exc:
                return exc.response.status_code

        results = await asyncio.gather(*(one_attempt() for _ in range(60)))
        assert "accepted" not in results  # refused before accept; uvicorn answers a pre-accept close with 403
        assert set(results) == {403}
        assert len(server._live_transports) - baseline == cap
        assert adm.admission().open_sockets("127.0.0.1") == cap

        for sock in held:
            await sock.close()
        held.clear()
        for _ in range(100):
            if adm.admission().open_sockets("127.0.0.1") == 0 and len(server._live_transports) == baseline:
                break
            await asyncio.sleep(0.05)
        assert adm.admission().open_sockets("127.0.0.1") == 0
        assert len(server._live_transports) == baseline

        # Connect/drop cycles after the storm: every slot comes back, and a real RPC is served.
        for _ in range(3 * cap):
            async with connect(url) as sock:
                await asyncio.wait_for(sock.recv(), 10)
        async with connect(url) as sock:
            await sock.send(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {}}))
            while True:
                reply = json.loads(await asyncio.wait_for(sock.recv(), 10))
                if reply.get("id") == 1:
                    break
            assert "result" in reply, reply
    finally:
        for sock in held:
            await sock.close()
        await stop_gateway_api(handle)
        if runner._session_db is not None:
            await runner._session_db.close()
