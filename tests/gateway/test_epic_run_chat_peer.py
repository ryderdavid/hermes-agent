"""The chat that started an epic run sees its cards in Threads and controls it with /epic (hermes-agent-dkt.26).

Real owner over the ticketed WebSocket (``fixtures/epic_chat_peer.py``), isolated temp boards.
"""
import json
from pathlib import Path
import subprocess
import sys

import pytest

from tests.gateway.fixtures.local_recovery_probe import child_env


@pytest.fixture(scope='module')
def receipt(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('epic-chat')
    root = Path(__file__).resolve().parents[2]
    home, user, boards = tmp_path / 'state', tmp_path / 'user', tmp_path / 'boards'
    for path in (home, user, boards):
        path.mkdir()
    env = child_env()
    env.update(HOME=str(user), USERPROFILE=str(user), HERMES_HOME=str(home), HERMES_KANBAN_HOME=str(boards),
               PYTHONPATH=str(root), PYTHONUNBUFFERED='1')
    for pinned in ('HERMES_KANBAN_DB', 'HERMES_KANBAN_TASK', 'HERMES_KANBAN_BOARD'):
        env.pop(pinned, None)
    result = subprocess.run([sys.executable, str(root / 'tests/gateway/fixtures/epic_chat_peer.py')],
                            cwd=root, env=env, capture_output=True, text=True, timeout=120, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads((home / 'receipt.json').read_text())


def test_run_cards_appear_in_the_originating_chats_threads(receipt):
    ids = receipt['ids']
    assert [row['task_id'] for row in receipt['threads']['threads']] == [ids['card']]
    assert receipt['threads']['threads'][0]['title'] == 'Fold the composer'
    assert receipt['other_threads']['threads'] == []


def test_epic_commands_run_through_slash_exec_in_the_originating_chat(receipt):
    run_id = receipt['ids']['run']
    status = receipt['status']
    assert status['type'] == 'exec' and f"Run {run_id} (epic bd-epic) is active." in status['output']
    assert 'Writers: 0 of 2' in status['output'] and 'Open questions: none.' in status['output']
    assert receipt['other_pause']['output'] == 'This chat has no unfinished epic run.'
    assert 'is paused' in receipt['pause']['output']
    assert receipt['paused_status'] == 'paused' and receipt['paused_claim'] is False
    assert 'active again' in receipt['resume']['output'] and receipt['resumed_status'] == 'active'
