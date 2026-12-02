"""The agent-side surface of the restart helper must pass the gateway lifecycle guard as-is.

The guard (``cron/lifecycle_guard.py``) hard-blocks lifecycle commands from inside the
supervised gateway and reads scripts a command executes. The helper exists so the agent never
needs such a command: the agent only runs the request client, and the client (read by the guard
when executed by path) must not look like one. The guard is never modified to make this pass.
hermes-agent-166.
"""

from __future__ import annotations

import pytest

from cron.lifecycle_guard import check_gateway_lifecycle, scan_gateway_lifecycle
from tests.helper.conftest import CLIENT_PATH, HELPER_DIR, REPO_ROOT

AGENT_COMMANDS = [
    "python3 helper/restart-helper/request-restart --target gateway --wait",
    "python3 helper/restart-helper/request-restart --target dashboard --wait",
    "python3 helper/restart-helper/request-restart --target both --expected-ref release --wait",
    "helper/restart-helper/request-restart --target gateway --wait",
    "./helper/restart-helper/request-restart --target both --reason 'deploy v0.23.0-you.4'",
    "python3 helper/restart-helper/request-restart --status 0123456789abcdef",
    "bash helper/restart-helper/install.sh --dry-run",
    "bash helper/restart-helper/install.sh status",
    "helper/restart-helper/install.sh uninstall --dry-run",
]


@pytest.mark.parametrize("command", AGENT_COMMANDS)
def test_agent_side_commands_are_not_flagged(command):
    assert scan_gateway_lifecycle(command, cwd=str(REPO_ROOT)) == (False, None)


@pytest.mark.parametrize(
    "script",
    [CLIENT_PATH, HELPER_DIR / "restart_helper_protocol.py", HELPER_DIR / "install.sh"],
    ids=lambda p: p.name,
)
def test_agent_side_scripts_pass_the_cron_script_scan(script):
    check_gateway_lifecycle(prompt=None, script=str(script))  # raises GatewayLifecycleBlocked if flagged


def test_guard_still_blocks_a_direct_restart():
    """Control: the scan is live, so the passes above are meaningful."""
    assert scan_gateway_lifecycle("hermes gateway restart", cwd=str(REPO_ROOT))[0] is True
