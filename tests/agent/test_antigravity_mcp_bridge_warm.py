"""The Hermes MCP server is warmed before agy connects (hermes-agent-0ee.10).

A Hermes home a process has not run under gets its own dependency environment on first launch
(about 16 s on 2026-12-03). agy waits 10 s for the session's MCP servers, so on a cold home the
hermes server never registered and the agent saw no tools: the live qualification failed its
tool-allowlist, fixed-denies and handoff checks. The bridge now starts the server once, with no
input, before agy is spawned; the slow first launch happens there.
"""

import sys
import time

from agent.transports.antigravity_run_worker_mcp import McpBridge


def _bridge(script, tmp_path):
    return McpBridge({}, log_path=str(tmp_path / "mcp-server.log"), argv=[sys.executable, "-c", script])


def test_warm_runs_the_server_to_its_end_once(tmp_path):
    marker = tmp_path / "started"
    script = f"import sys, time; time.sleep(0.3); open({str(marker)!r}, 'a').write('x'); sys.stdin.read()"
    bridge = _bridge(script, tmp_path)
    try:
        started = time.monotonic()
        assert bridge.warm(timeout=10) is None
        assert time.monotonic() - started >= 0.3, "warm returned before the server's start-up finished"
        assert marker.read_text() == "x"
        assert bridge.servers == [], "warming is not a connection: no relay server is left running"
    finally:
        bridge.close()


def test_a_server_that_fails_to_start_is_reported(tmp_path):
    bridge = _bridge("import sys; sys.stderr.write('boom'); sys.exit(3)", tmp_path)
    try:
        assert bridge.warm(timeout=10) == "the hermes MCP server exited with 3 on start"
        assert "boom" in (tmp_path / "mcp-server.log").read_text()
    finally:
        bridge.close()


def test_a_server_that_never_comes_up_is_reported(tmp_path):
    bridge = _bridge("import time; time.sleep(30)", tmp_path)
    try:
        assert bridge.warm(timeout=0.5) == "the hermes MCP server did not come up within 0s"
    finally:
        bridge.close()
