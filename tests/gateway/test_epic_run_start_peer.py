"""``/epic start`` proposes a run for the chat; its agent confirms after the person's yes (hermes-agent-dkt.41).

Real owner over the ticketed WebSocket (``fixtures/epic_start_peer.py``), an isolated temp board and a
disposable Beads repository.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from tests.gateway.fixtures.local_recovery_probe import child_env

BD = shutil.which('bd') or next((p for p in ('/opt/homebrew/bin/bd', '/usr/local/bin/bd') if os.access(p, os.X_OK)), None)
pytestmark = pytest.mark.skipif(BD is None, reason='bd is not installed')


def _run(argv, cwd, env):
    proc = subprocess.run(argv, cwd=cwd, env=env, capture_output=True, text=True, timeout=180,
                          stdin=subprocess.DEVNULL, check=False)
    assert proc.returncode == 0, f'{argv}: {proc.stderr or proc.stdout}'
    return proc.stdout.strip().splitlines()[-1] if proc.stdout.strip() else ''


@pytest.fixture(scope='module')
def receipt(tmp_path_factory):
    tmp_path = tmp_path_factory.mktemp('epic-start').resolve()
    root = Path(__file__).resolve().parents[2]
    home, user, boards = tmp_path / 'state', tmp_path / 'user', tmp_path / 'boards'
    for path in (home, user, boards):
        path.mkdir()
    (user / '.config' / 'bd').mkdir(parents=True)
    (user / '.config' / 'bd' / 'config.yaml').write_text('metrics:\n  disabled: true\n  notice_shown: true\n')
    (user / '.gitconfig').write_text('[user]\n\tname = Test\n\temail = test@example.invalid\n[init]\n\tdefaultBranch = main\n')
    env = child_env()
    env.update(HOME=str(user), USERPROFILE=str(user), TMPDIR=str(tmp_path), GIT_CONFIG_NOSYSTEM='1',
               BD_NON_INTERACTIVE='1', PATH=os.pathsep.join([str(Path(BD).parent), env.get('PATH', '')]))
    repo = tmp_path / 'app'
    _run(['git', 'init', '-q', str(repo)], tmp_path, env)
    (repo / 'openspec' / 'changes' / 'fold-composer' / 'specs').mkdir(parents=True)
    (repo / 'openspec' / 'changes' / 'fold-composer' / 'design.md').write_text('# Design\n')
    _run(['git', 'add', '-A'], repo, env)
    _run(['git', 'commit', '-q', '-m', 'init'], repo, env)
    _run([BD, 'init', '--non-interactive', '--prefix', 'app', '--skip-agents', '--skip-hooks'], repo, env)
    epic = _run([BD, 'create', 'Fold the composer', '--type', 'epic', '--silent'], repo, env)
    _run([BD, 'create', 'Composer folds', '--parent', epic, '--silent', '--acceptance', '- it folds',
          '-d', 'Scope: src/composer'], repo, env)
    env.update(HERMES_HOME=str(home), HERMES_KANBAN_HOME=str(boards), PYTHONPATH=str(root), PYTHONUNBUFFERED='1',
               EPIC_START_REPO=str(repo), EPIC_START_EPIC=epic)
    for pinned in ('HERMES_KANBAN_DB', 'HERMES_KANBAN_TASK', 'HERMES_KANBAN_BOARD', 'HERMES_EPIC_RUN_WORKER'):
        env.pop(pinned, None)
    result = subprocess.run([sys.executable, str(root / 'tests/gateway/fixtures/epic_start_peer.py')],
                            cwd=root, env=env, capture_output=True, text=True, timeout=300, check=False)
    assert result.returncode == 0, result.stdout + result.stderr
    data = json.loads((home / 'receipt.json').read_text())
    data['epic'], data['home'] = epic, str(home.resolve())
    return data


def test_epic_start_through_slash_exec_replies_with_the_proposal(receipt):
    start = receipt['start']
    assert start['type'] == 'exec', start
    out = start['output']
    assert out.startswith(f"Proposal to run epic {receipt['epic']} (Fold the composer).")
    assert 'Composer folds' in out and 'it folds: no probe yet' in out
    assert 'must be settled before the run can start: No default worker route is chosen.' in out
    assert 'say "confirm ' in out


def test_the_chats_agent_confirms_only_a_settled_proposal_after_the_yes(receipt):
    assert receipt['early_confirm']['reason'] == 'unresolved'
    assert receipt['early_confirm']['text'].startswith('The run did not start: these must be settled first:')
    assert receipt['revised']['outcome'] == 'proposed' and receipt['revised']['blocking'] == []
    confirmed = receipt['confirmed']
    assert confirmed['outcome'] == 'started', confirmed
    [run] = receipt['runs']
    assert run['id'] == confirmed['run_id'] and run['epic_id'] == receipt['epic']
    assert json.loads(run['origin']) == {'session_id': receipt['target'], 'home': receipt['home']}
    # The run is this chat's: /epic status reaches it.
    assert f"Run {run['id']} (epic {receipt['epic']}) is active." in receipt['status']['output']
