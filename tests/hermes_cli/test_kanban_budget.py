"""A finite budget with a real progress test (beads-epic-runner Decision 4, hermes-agent-dkt.6)."""
from hermes_cli.kanban_budget import (
    DEFAULT_CARD_MAX_RUNTIME_SECONDS, DEFAULT_CARD_MAX_TURNS, DEFAULT_ISSUE_ELAPSED_CAP_SECONDS,
    DEFAULT_MAX_ATTEMPTS_WITHOUT_PROGRESS, Attempt, assess_progress, attempts_without_progress,
    card_limits, elapsed_cap_reached)


def test_commits_without_a_newly_passing_check_or_reproduced_failure_are_no_progress():
    history = [
        Attempt('a1', checks={'c1': True, 'c2': False}, reproduced=frozenset({'c2'}), commits=('s1',)),
        # More commits, the same check results, and the same reproduced failure again.
        Attempt('a2', checks={'c1': True, 'c2': False}, reproduced=frozenset({'c2'}), commits=('s2', 's3')),
        Attempt('a3', checks={}, commits=('s4',)),
    ]
    verdict = assess_progress(history)
    assert verdict.progress is False and verdict.attempt_id == 'a3'
    assert 'commit' in verdict.reason and 'not progress' in verdict.reason
    assert assess_progress(history[:2]).progress is False
    assert attempts_without_progress(history) == 2


def test_a_newly_passing_check_is_progress():
    history = [Attempt('a1', checks={'c1': False}, commits=('s1',)),
               Attempt('a2', checks={'c1': True}, commits=('s2',))]
    verdict = assess_progress(history)
    assert verdict.progress and verdict.newly_passing == ('c1',) and 'c1' in verdict.reason
    assert attempts_without_progress(history) == 0


def test_a_newly_reproduced_failure_recorded_in_the_handoff_is_progress():
    history = [Attempt('a1', checks={'bug': False}),
               Attempt('a2', checks={'bug': False}, reproduced=frozenset({'bug'}))]
    verdict = assess_progress(history)
    assert verdict.progress and verdict.newly_reproduced == ('bug',)
    # A failing check the handoff does not record as reproduced is not progress.
    assert assess_progress(history[:1]).progress is False


def test_a_failure_after_its_check_passed_is_a_regression_not_progress():
    history = [Attempt('a1', checks={'c1': True}), Attempt('a2', checks={'c1': False}, reproduced=frozenset({'c1'}))]
    assert assess_progress(history).progress is False


def test_confirmed_restarts_do_not_count():
    history = [
        Attempt('a1', checks={'c1': False}, commits=('s1',)),          # charged, no progress
        Attempt('a2', confirmed_restart=True),                          # free
        Attempt('a3', end_cause='confirmed_restart', commits=('s2',)),  # free, cause on the end record
        Attempt('a4', end_cause='confirmed_provider_outage'),           # free (Decision 1)
    ]
    assert attempts_without_progress(history) == 1
    assert assess_progress(history).attempt_id == 'a1'
    # A free attempt's results set no baseline: the next charged pass is still new.
    with_pass = history[:1] + [Attempt('r', confirmed_restart=True, checks={'c1': True}),
                               Attempt('a5', checks={'c1': True})]
    assert assess_progress(with_pass).progress and assess_progress(with_pass).attempt_id == 'a5'
    # An ordinary crash, or a restart nobody confirmed, is charged.
    charged = history[:1] + [Attempt('a6', end_cause='crashed'), Attempt('a7', end_cause='interrupted')]
    assert attempts_without_progress(charged) == 3
    assert assess_progress([Attempt('r', confirmed_restart=True)]).reason == 'no charged attempts'


def test_progress_resets_the_no_progress_streak():
    history = [Attempt('a1', checks={'c1': False}), Attempt('a2', checks={'c1': True}),
               Attempt('a3', checks={'c1': True}, commits=('s',)), Attempt('a4', checks={'c1': True})]
    assert attempts_without_progress(history) == 2


def test_elapsed_cap_runs_across_retries():
    history = [Attempt('a1', started_at=1000.0), Attempt('a2', confirmed_restart=True, started_at=5000.0),
               Attempt('a3', started_at=9000.0)]
    assert elapsed_cap_reached(history, now=1000.0 + 3600, cap_seconds=3600)
    assert not elapsed_cap_reached(history, now=1000.0 + 3599, cap_seconds=3600)
    assert not elapsed_cap_reached([Attempt('a1')], now=10 ** 9, cap_seconds=1)


def test_card_limits_override_then_config_then_placeholder():
    defaults = card_limits(None)
    assert (defaults.max_turns, defaults.max_runtime_seconds, defaults.issue_elapsed_cap_seconds,
            defaults.max_attempts_without_progress) == (
        DEFAULT_CARD_MAX_TURNS, DEFAULT_CARD_MAX_RUNTIME_SECONDS, DEFAULT_ISSUE_ELAPSED_CAP_SECONDS,
        DEFAULT_MAX_ATTEMPTS_WITHOUT_PROGRESS)
    cfg = {'card_max_turns': 7, 'card_max_runtime_seconds': 600, 'issue_elapsed_cap_seconds': 900,
           'max_attempts_without_progress': 4}
    assert card_limits(cfg).as_dict() == {'max_turns': 7, 'max_runtime_seconds': 600,
                                          'issue_elapsed_cap_seconds': 900, 'max_attempts_without_progress': 4}
    assert card_limits(cfg, card_max_turns=3, card_max_runtime_seconds=120).max_turns == 3
    assert card_limits(cfg, card_max_turns=3, card_max_runtime_seconds=120).max_runtime_seconds == 120
    # Unusable values never disable a limit: they fall back.
    bad = {'card_max_turns': 0, 'card_max_runtime_seconds': None, 'issue_elapsed_cap_seconds': True,
           'max_attempts_without_progress': 'lots'}
    assert card_limits(bad, card_max_turns=-1) == defaults
