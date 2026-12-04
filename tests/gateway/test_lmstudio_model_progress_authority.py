"""A session-authority turn (the app's path) relays LM Studio preparation progress as execution
events and completes with its timings (hermes-agent-0ee.7). The agent is built inside the turn
here, so a cold load during construction is relayed too."""
from types import SimpleNamespace

from gateway.config import Platform
from agent import lmstudio_progress as lp


def _authority_turn(run_conversation, *, on_build=None):
    from gateway.run_turn_runner import TurnRunner
    from gateway.session import SessionSource
    from gateway.session_results import execution_result
    from gateway.turn_context import TurnContext
    from tests.gateway.test_local_viewer_events_submit import _gateway_runner, _RecordingAgent

    class _Agent(_RecordingAgent):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            if on_build is not None:
                on_build(self)  # what ``_ensure_lmstudio_runtime_loaded`` does at construction

        def run_conversation(self, message, **kwargs):
            return run_conversation(self)

    ctx = TurnContext(
        source=SessionSource(platform=Platform.LOCAL, chat_id='sid', user_id='u'),
        message='hi', history=[], session_id='sid', session_key='key', user_config={},
        AIAgent=_Agent, resolve_display_setting=lambda *_a: False,
        _run_still_current=lambda: True, _hooks_ref=SimpleNamespace(loaded_hooks=False))
    captured, published = {}, []
    token = execution_result.set(captured)
    try:
        turn = TurnRunner(_gateway_runner(), ctx)
        turn._approval_owner = (SimpleNamespace(sessions={'sid': SimpleNamespace(tool_progress_mode=None)},
                                                profile_id='p', adopt_agent=lambda *a: None), 'owner-sid', 1)
        turn._publish_execution = lambda event_type, payload: published.append((event_type, payload)) or True
        delivered = turn.run_sync()
    finally:
        execution_result.reset(token)
    from gateway.session_results import prepare_result
    from gateway.session_settlement_recovery import completion_payload
    row = {'admission_id': 'a1', 'request_id': 'r1', 'payload': {'text': 'hi'}}
    outcome, _stored = prepare_result(row, delivered['final_response'], 'completed', captured)
    complete = completion_payload(row, {'outcome': outcome}, delivered['final_response'], captured)
    return [p for e, p in published if e == 'model.progress'], complete


def _load(agent):
    turn = lp.current_turn(agent)
    turn.throttle.start(lp.PHASE_LOAD, 'Tiny 3B')
    turn.throttle.end(lp.PHASE_LOAD, 'Tiny 3B')
    turn.record_load(6.0)


def _read(agent):
    turn = lp.current_turn(agent)
    turn.calls += 1
    turn.throttle.start(lp.PHASE_READ, 'Tiny 3B')
    turn.read_seconds = 0.75
    turn.throttle.end(lp.PHASE_READ, 'Tiny 3B')
    return {'final_response': 'ok', 'messages': []}


def test_cold_build_in_the_turn_streams_load_then_read_and_completes_with_timings():
    progress, complete = _authority_turn(_read, on_build=_load)
    assert [(p['phase'], p['progress']) for p in progress] == [
        ('load', 0.0), ('load', 1.0), ('read', 0.0), ('read', 1.0)]
    assert {p['session_id'] for p in progress} == {'owner-sid'}
    assert complete['timings'] == {'load_seconds': 6.0, 'read_seconds': 0.75, 'tokens_per_second': None,
                                   'cold_start': True}
    from tui_gateway.contracts.registry import check_payload
    for payload in progress:
        check_payload('model.progress', payload)


def test_warm_turn_streams_read_only():
    progress, complete = _authority_turn(_read)
    assert [(p['phase'], p['progress']) for p in progress] == [('read', 0.0), ('read', 1.0)]
    assert complete['timings']['cold_start'] is False and complete['timings']['load_seconds'] is None


def test_other_routes_complete_without_timings():
    progress, complete = _authority_turn(lambda _agent: {'final_response': 'ok', 'messages': []})
    assert progress == [] and 'timings' not in complete
