"""A chat's viewer reads the Kanban cards that chat launched, and nothing else (hmy-sjz.4).

Real owner over the ticketed WebSocket (``fixtures/kanban_threads_peer.py``): cards created through the
real ``kanban_create`` handler, isolated temp boards, the profile's own ``state.db``.
"""
import json
from pathlib import Path
import subprocess
import sys

import pytest

from tests.gateway.fixtures.local_recovery_probe import child_env

_ROW_KEYS = {'task_id', 'board', 'title', 'status', 'board_status', 'block_kind', 'update', 'update_kind',
             'created_at', 'updated_at', 'current_run_id', 'runs', 'runs_total'}


@pytest.fixture(scope='module')
def receipt(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('kanban-threads')
    root = Path(__file__).resolve().parents[2]
    home, user, boards = tmp_path / 'state', tmp_path / 'user', tmp_path / 'boards'
    for path in (home, user, boards):
        path.mkdir()
    env = child_env()
    env.update(HOME=str(user), USERPROFILE=str(user), HERMES_HOME=str(home), HERMES_KANBAN_HOME=str(boards),
               PYTHONPATH=str(root), PYTHONUNBUFFERED='1')
    for pinned in ('HERMES_KANBAN_DB', 'HERMES_KANBAN_TASK', 'HERMES_KANBAN_BOARD'):
        env.pop(pinned, None)
    result = subprocess.run([sys.executable, str(root / 'tests/gateway/fixtures/kanban_threads_peer.py')],
                            cwd=root, env=env, capture_output=True, text=True, timeout=120, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
    return json.loads((home / 'receipt.json').read_text())


def _rows(reply):
    return {row['task_id']: row for row in reply['threads']}


def test_only_this_chats_launched_cards_are_listed_once(receipt):
    ids, rows = receipt['ids'], _rows(receipt['list'])
    assert receipt['empty']['threads'] == [] and receipt['empty']['next_cursor'] is None
    assert set(rows) == {ids[k] for k in ('running', 'blocked', 'queued', 'side', 'retried', 'elsewhere')}
    assert len(receipt['list']['threads']) == len(rows)  # retried creation: one row
    assert receipt['list_again'] == receipt['list']  # polling / reconnecting never duplicates
    assert rows[ids['side']]['board'] == 'side'
    # The other chat sees its own cards, including the one the model tried to point at this chat.
    assert set(_rows(receipt['other_list'])) == {ids['foreign'], ids['forged']}


def test_status_update_and_run_history(receipt):
    ids, rows = receipt['ids'], _rows(receipt['list'])
    running = rows[ids['running']]
    assert running['status'] == 'running' and running['update'] == 'Folded layout clears the nav bar.'
    assert running['update_kind'] == 'progress'
    assert [r['run_id'] for r in running['runs']] == [ids['current_run'], ids['first_run']]
    assert running['runs'][1]['outcome'] == 'crashed' and running['runs'][1]['summary'] == 'Run 1 interrupted'
    assert running['runs_total'] == 2 and all(r['transcript'] for r in running['runs'])
    blocked = rows[ids['blocked']]
    # A Kanban block is a board state with its reason, never a chat approval.
    assert (blocked['status'], blocked['update_kind'], blocked['block_kind']) == ('blocked', 'block', 'needs_input')
    assert blocked['update'] == 'Needs an unfolded-device check'
    # Blocking records its own attempt; with no worker it has no transcript.
    assert [(r['status'], r['transcript']) for r in blocked['runs']] == [('blocked', False)]
    queued = rows[ids['queued']]
    assert queued['status'] == 'queued' and queued['runs'] == [] and queued['update'] is None
    assert rows[ids['elsewhere']]['runs'][0]['transcript'] is False


def test_rows_are_redacted_and_carry_no_private_metadata(receipt):
    text = json.dumps(receipt['list'])
    for private in ('BODY_PRIVATE', 'WORKSPACE_PRIVATE', 'FOREIGN_PRIVATE', 'FORGED_PRIVATE', 'LEGACY_PRIVATE',
                    'sk-proj-ABCDEFGHIJ', 'claim', 'assignee', 'worker-a'):
        assert private not in text, private
    for row in receipt['list']['threads']:
        assert set(row) == _ROW_KEYS


def test_pages_are_bounded_and_disjoint(receipt):
    first, second = receipt['page1'], receipt['page2']
    assert len(first['threads']) == 2 and first['next_cursor']
    assert not {r['task_id'] for r in first['threads']} & {r['task_id'] for r in second['threads']}
    assert [r['task_id'] for r in first['threads'] + second['threads']] == \
        [r['task_id'] for r in receipt['list']['threads']][:4]


def test_worker_transcript_is_the_workers_own_prose(receipt):
    reply = receipt['transcript']
    assert reply['available'] and reply['running'] and reply['run_id'] == receipt['ids']['current_run']
    texts = [r['text'] for r in reply['rows']]
    assert texts[0] == 'The composer actions fit at cover-screen width.'
    assert texts[1].startswith('Testing Back with a draft.') and 'sk-proj-ABCDEFGHIJ' not in texts[1]
    assert 'WORKER_PROMPT_PRIVATE' not in json.dumps(reply) and 'TOOL_OUTPUT_PRIVATE' not in json.dumps(reply)
    old = receipt['transcript_old_run']
    assert old['available'] and old['run_id'] == receipt['ids']['first_run'] and old['rows'] == []


def test_unreadable_references_answer_alike(receipt):
    for name in ('transcript_blocked', 'transcript_foreign', 'transcript_forged', 'transcript_legacy',
                 'transcript_wrong_board', 'transcript_foreign_run', 'transcript_elsewhere',
                 'transcript_unknown_board'):
        reply = receipt[name]
        assert reply['available'] is False and reply['rows'] == [] and not reply['running'], (name, reply)
        assert set(reply) == {'session_id', 'board', 'task_id', 'run_id', 'available', 'running', 'rows',
                              'truncated'}, name


def test_refusals_and_no_controls(receipt):
    assert receipt['bad_limit']['message'] == 'invalid_params'
    assert receipt['bad_cursor']['message'] == 'invalid_params'
    assert receipt['unknown_key']['message'] == 'invalid_params'
    assert receipt['unknown_session']['message'] == 'not_found'
    assert receipt['foreign_profile']['message'] == 'profile_mismatch'
    # There is no Kanban control verb on the chat surface.
    assert receipt['steer']['code'] == -32601
