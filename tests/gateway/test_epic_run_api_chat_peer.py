"""An API-server session chat owns its epic run (hermes-agent-dkt.53).

Real owner and API server (``fixtures/epic_api_chat_peer.py``), isolated temp boards, a loopback model
peer. Two gateway processes on one home: the first dies between writing the receipt into the chat and
acknowledging it; the second is the restart.
"""
import json
from pathlib import Path
import subprocess
import sys

import pytest

from tests.gateway.fixtures.local_recovery_probe import child_env


@pytest.fixture(scope='module')
def receipts(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('epic-api-chat')
    root = Path(__file__).resolve().parents[2]
    home, user, boards = tmp_path / 'state', tmp_path / 'user', tmp_path / 'boards'
    for path in (home, user, boards):
        path.mkdir()
    env = child_env()
    env.update(HOME=str(user), USERPROFILE=str(user), HERMES_HOME=str(home), HERMES_KANBAN_HOME=str(boards),
               PYTHONPATH=str(root), PYTHONUNBUFFERED='1')
    for pinned in ('HERMES_KANBAN_DB', 'HERMES_KANBAN_TASK', 'HERMES_KANBAN_BOARD'):
        env.pop(pinned, None)
    out = {}
    for phase in ('first', 'restart'):
        result = subprocess.run([sys.executable, str(root / 'tests/gateway/fixtures/epic_api_chat_peer.py')],
                                cwd=root, env={**env, 'EPIC_PHASE': phase}, stdin=subprocess.DEVNULL,
                                capture_output=True, text=True, timeout=150, check=False)
        assert result.returncode == 0, result.stdout + result.stderr
        out[phase] = json.loads((home / f'receipt-{phase}.json').read_text())
    return out


def test_epic_status_in_an_api_chat_runs_the_command_not_the_model(receipts):
    first = receipts['first']
    run_id = first['run_id']
    assert 'LOCAL_ACK' in first['plain']['message']['content']  # plain text still reaches the model
    status = first['status']
    assert status['status'] == 'completed' and status['session_id'] == 'epic-api-chat'
    assert status['message']['content'].startswith(f'Run {run_id} (epic bd-epic) is active.')
    assert 'Writers: 0 of 2' in status['message']['content']
    streamed = first['status_stream']
    assert 'event: assistant.completed' in streamed and f'Run {run_id} (epic bd-epic) is active.' in streamed
    assert 'event: run.completed' in streamed
    assert first['peer_pause']['message']['content'].startswith("Only this chat's owner")
    assert first['status_after_peer_pause'] == 'active'
    assert first['model_calls_for_epic'] == 0


def test_a_receipt_reaches_the_chat_with_no_viewer_once_across_a_restart(receipts):
    first, restart = receipts['first'], receipts['restart']
    message_id = first['message_id']
    assert first['viewers'] == 0  # the 7.1 condition: nobody viewing the API session
    assert first['delivered'] == [0, 0]  # died before the acknowledgement
    assert [r['content'] for r in first['rows']] == ['Run delivered: PR #7, staging revision abc123, 2 of 2 probes passed.']
    assert first['pending'] == [message_id]

    assert restart['delivered'] == [1, 0] and restart['delivered_again'] == [0, 0]
    (row,) = restart['rows']
    assert row['role'] == 'assistant' and row['id'] == first['rows'][0]['id']
    assert restart['row']['status'] == 'delivered' and restart['row']['delivered_at']
    shown = [m for m in restart['http_messages']['data'] if 'staging revision abc123' in (m.get('content') or '')]
    assert len(shown) == 1 and shown[0]['role'] == 'assistant'


def test_a_live_viewer_gets_the_frame_without_a_transcript_copy(receipts):
    restart = receipts['restart']
    assert restart['viewer_delivered'] == [1, 0]
    assert restart['viewer_frame']['key'] == restart['blocker_id'] == restart['viewer_frame']['id']
    assert restart['viewer_frame']['text'] == 'Run is waiting on parked bd-1.'
    assert restart['viewer_rows'] == []
