"""hmy-sjz.5: a listed child keeps its live tail after the phone reconnects and the resident parent is
rebuilt or evicted, over the canonical owner's authenticated wire; foreign and ambiguous children stay
unavailable and Steer / Stop stay pinned to the resident parent."""
import json
from pathlib import Path
import subprocess
import sys

import pytest

from tests.gateway.fixtures.local_recovery_probe import child_env

_UNAVAILABLE = {'available': False, 'text': '', 'truncated': False}


@pytest.fixture(scope='module')
def receipt(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('tail-rebind')
    root = Path(__file__).resolve().parents[2]
    home, user = tmp_path / 'state', tmp_path / 'user'
    home.mkdir()
    user.mkdir()
    env = child_env()
    env.update(HOME=str(user), USERPROFILE=str(user), HERMES_HOME=str(home),
               PYTHONPATH=str(root), PYTHONUNBUFFERED='1')
    result = subprocess.run([sys.executable, str(root / 'tests/gateway/fixtures/subagent_tail_rebind_peer.py')],
                            cwd=root, env=env, capture_output=True, text=True, timeout=90, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
    data = json.loads((home / 'receipt.json').read_text())
    assert data.get('ok'), data
    return data


def _unavailable(tail, name):
    return tail == {'subagent_id': name, **_UNAVAILABLE}


@pytest.mark.parametrize('phase', ['resident', 'rebuilt', 'evicted'])
def test_owned_child_tail_follows_the_conversation(receipt, phase):
    snap = receipt[phase]
    assert 'owned' in snap['list'], snap
    tail = snap['tail']['owned']
    assert tail['available'] and tail['text'].endswith('OWNED_TAIL\n') and not tail['truncated'], tail


@pytest.mark.parametrize('phase', ['resident', 'rebuilt', 'evicted'])
def test_foreign_and_ambiguous_children_stay_unavailable(receipt, phase):
    snap = receipt[phase]
    for name in ('foreign_chat', 'foreign_profile', 'forged', 'missing'):
        assert _unavailable(snap['tail'][name], name), (phase, name, snap['tail'][name])
    assert 'foreign_chat' not in snap['list'] and 'foreign_profile' not in snap['list']


def test_controls_stay_pinned_to_the_resident_parent(receipt):
    assert receipt['resident']['steer']['status'] == 'queued'
    for phase in ('rebuilt', 'evicted'):
        assert receipt[phase]['steer']['status'] == 'rejected', receipt[phase]
        assert receipt[phase]['interrupt']['found'] is False, receipt[phase]


def test_another_session_or_profile_cannot_read_it(receipt):
    assert _unavailable(receipt['foreign_session'], 'owned'), receipt['foreign_session']
    assert receipt['foreign_profile_param']['message'] == 'profile_mismatch', receipt['foreign_profile_param']
