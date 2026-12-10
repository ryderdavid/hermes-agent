"""Real prompt-reading percentages from LM Studio's live server log (hermes-agent-0ee.8).

``lms log stream -s server --json`` is replaced by a fake process whose stdout the test writes, so
nothing here touches the real LM Studio. The watcher routes each progress line to the one read
waiting on that model, idles the CLI out when nobody waits, and gives nothing when a line could
belong to either of two reads.
"""

import json
import queue
import threading
import time
from types import SimpleNamespace

import pytest

from agent import lmstudio_progress as lp
from agent import lmstudio_read_watch as rw


def _server(content, level="info"):
    return json.dumps({"timestamp": 1, "data": {"type": "server.log", "content": content, "level": level}})


def _launch(task, slot=1):
    return _server(f"[2026-12-03 22:52:00][DEBUG] 27.18.597.760 I slot launch_slot_: id  {slot} | task {task} "
                   "| processing task, is_child = 0", "debug")


def _timing(task, n=2048, slot=1):
    return _server(f"[2026-12-03 22:52:07][DEBUG] 27.25.472.074 I slot print_timing: id  {slot} | task {task} "
                   f"| prompt processing, n_tokens =   {n}, progress = 0.50, t =   5.59 s / 58.10 tokens per second",
                   "debug")


def _release(task, slot=1):
    return _server(f"[2026-12-03 22:52:35][DEBUG] 27.53.707.548 I slot      release: id  {slot} | task {task} "
                   "| stop processing: n_tokens = 573, truncated = 0", "debug")


def _line(model, pct, level="INFO"):
    content = f"[2026-12-03 22:18:28][{level}][{model}] Prompt processing progress: {pct}%"
    return json.dumps({"timestamp": 1, "data": {"type": "server.log", "content": content, "level": level.lower()}})


class _Stdout:
    def __init__(self):
        self.lines: queue.Queue = queue.Queue()

    def __iter__(self):
        while True:
            line = self.lines.get()
            if line is None:
                return
            yield line + "\n"


class _FakeProc:
    def __init__(self, argv):
        self.argv, self.stdout, self.returncode, self.pid = argv, _Stdout(), None, 4242
        self.stdout.lines.put("Streaming logs from LM Studio")

    def poll(self):
        return self.returncode

    def write(self, line):
        self.stdout.lines.put(line)

    def terminate(self):
        self.returncode = -15
        self.stdout.lines.put(None)

    def wait(self, timeout=None):
        return self.returncode

    def kill(self):
        self.terminate()


class _Popen:
    def __init__(self):
        self.procs: list[_FakeProc] = []

    def __call__(self, argv, **_kwargs):
        proc = _FakeProc(argv)
        self.procs.append(proc)
        return proc


def _wait_for(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return False


@pytest.fixture
def popen():
    return _Popen()


@pytest.fixture
def watcher(popen):
    w = rw.ReadProgressWatcher(lms_path=lambda: "/fake/lms", popen=popen, idle_stop=0.05, retry_after=60)
    yield w
    w.stop()


# ── parsing ───────────────────────────────────────────────────────────────────────────────


def test_parses_the_progress_line_lm_studio_writes():
    assert rw.parse_line(_line("ornith-1.5-9b-uncensored", "17.5")) == ("ornith-1.5-9b-uncensored", 0.175)
    assert rw.parse_line(_line("m", "100.0")) == ("m", 1.0)


@pytest.mark.parametrize("line", [
    "Streaming logs from LM Studio",
    json.dumps({"data": {"type": "server.log", "content": "[2026-12-03][DEBUG] slot print_timing: progress = 0.17"}}),
    json.dumps({"data": {"type": "server.log", "content": "[2026-12-03][INFO][m] Running chat completion"}}),
    json.dumps(["not", "an", "event"]),
])
def test_ignores_every_other_line(line):
    assert rw.parse_line(line) is None


def test_parses_request_start_and_end():
    assert rw.parse_task(_launch(7058, slot=2)) == ("start", 7058)
    assert rw.parse_task(_timing(7059, slot=3)) == ("start", 7059)
    assert rw.parse_task(_release(7058, slot=2)) == ("end", 7058)
    assert rw.parse_task(_line("m", "40")) is None


def test_only_loopback_endpoints_use_the_local_cli():
    assert rw.on_this_machine("http://127.0.0.1:1234/v1")
    assert rw.on_this_machine("http://localhost:1234/v1")
    assert not rw.on_this_machine("http://192.168.1.20:1234/v1")
    assert not rw.on_this_machine("http://host.docker.internal:1234/v1")


# ── the watcher ───────────────────────────────────────────────────────────────────────────


def test_routes_progress_to_the_read_on_that_model(watcher, popen):
    seen = []
    sub = watcher.subscribe(["Ornith-9B"], seen.append)
    assert sub is not None and popen.procs[0].argv == ["/fake/lms", "log", "stream", "-s", "server", "--json"]
    popen.procs[0].write(_line("other-model", "50"))
    popen.procs[0].write(_line("ornith-9b", "25"))
    popen.procs[0].write(_line("ornith-9b", "60"))
    assert _wait_for(lambda: seen == [0.25, 0.6])


def test_two_reads_on_one_model_get_nothing(watcher, popen):
    first, second = [], []
    watcher.subscribe(["m"], first.append)
    watcher.subscribe(["m"], second.append)
    popen.procs[0].write(_line("m", "40"))
    popen.procs[0].write(_line("sentinel", "1"))
    time.sleep(0.1)
    assert first == [] and second == []


def test_one_process_serves_every_read_and_idles_out(watcher, popen):
    a = watcher.subscribe(["a"], lambda v: None)
    b = watcher.subscribe(["b"], lambda v: None)
    assert len(popen.procs) == 1
    a.close()
    b.close()
    b.close()  # idempotent
    assert _wait_for(lambda: popen.procs[0].returncode is not None)
    watcher.subscribe(["a"], lambda v: None)
    assert len(popen.procs) == 2 and popen.procs[1].returncode is None


def test_a_new_read_before_the_idle_stop_keeps_the_process(watcher, popen):
    watcher.subscribe(["a"], lambda v: None).close()
    watcher.subscribe(["a"], lambda v: None)
    time.sleep(0.15)
    assert len(popen.procs) == 1 and popen.procs[0].returncode is None


def test_a_side_request_never_lends_its_progress_to_the_turn(watcher, popen):
    """The 2026-12-03 22:52 log, replayed: a 325-token title request beside a 30k-token turn. Its
    98.8% used to reach the turn, whose bar then sat at 99% while the real read was at 5%."""
    seen = []
    watcher.subscribe(["ornith"], seen.append)
    proc = popen.procs[0]
    for line in (_launch(7058, 2), _launch(7059, 3), _line("ornith", "0.0"), _line("ornith", "0.0"),
                 _timing(7058, 325, 2), _line("ornith", "98.8"), _line("ornith", "5.6"), _timing(7059, 1723, 3),
                 _line("ornith", "100.0"), _timing(7059, 3767, 3), _line("ornith", "12.3"),
                 _release(7058, 2),  # the title request is done: one request left
                 _timing(7059, 5814, 3), _line("ornith", "19.0"), _line("ornith", "25.6")):
        proc.write(line)
    assert _wait_for(lambda: seen == [0.19, 0.256]), seen


def test_a_request_seen_only_by_its_timing_line_still_counts(watcher, popen):
    """A launch line can predate the stream's connection; the request's timing lines still mark it."""
    seen = []
    watcher.subscribe(["m"], seen.append)
    proc = popen.procs[0]
    for line in (_timing(1, 2048), _launch(2), _line("m", "40"), _release(2), _timing(2, 4096),
                 _line("m", "50"), _release(1), _line("m", "60")):
        proc.write(line)
    assert _wait_for(lambda: seen == [0.5, 0.6]), seen  # 40% came while both ran


def test_waits_for_the_stream_to_connect_before_returning(popen):
    class _Silent(_Popen):
        def __call__(self, argv, **kwargs):
            proc = super().__call__(argv, **kwargs)
            proc.stdout.lines.queue.clear()  # no banner yet
            return proc

    slow = _Silent()
    w = rw.ReadProgressWatcher(lms_path=lambda: "/fake/lms", popen=slow, idle_stop=0.05)
    done = threading.Event()
    threading.Thread(target=lambda: (w.subscribe(["m"], lambda v: None), done.set()), daemon=True).start()
    assert not done.wait(0.2), "subscribe returned before the stream connected"
    slow.procs[0].write("Streaming logs from LM Studio")
    assert done.wait(2)
    w.stop()


def test_no_cli_means_no_subscription():
    w = rw.ReadProgressWatcher(lms_path=lambda: None)
    assert w.subscribe(["m"], lambda v: None) is None


def test_a_dead_stream_backs_off_instead_of_respawning(watcher, popen):
    watcher.subscribe(["m"], lambda v: None)
    popen.procs[0].returncode = 1
    popen.procs[0].stdout.lines.put(None)  # the CLI exits on its own
    assert _wait_for(lambda: watcher._proc is None)
    assert watcher.subscribe(["m"], lambda v: None) is None
    assert len(popen.procs) == 1


def test_switched_off_by_env(monkeypatch):
    monkeypatch.setenv("HERMES_LMSTUDIO_READ_PROGRESS", "0")
    assert not rw.enabled()
    monkeypatch.setenv("HERMES_LMSTUDIO_READ_PROGRESS", "1")
    assert rw.enabled()


# ── in a gateway turn ─────────────────────────────────────────────────────────────────────


class _Recorder:
    def __init__(self):
        self.events = []

    def __call__(self, phase, progress, model):
        self.events.append((phase, progress, model))


def _agent():
    touched = []
    agent = SimpleNamespace(api_mode="chat_completions", provider="lmstudio", base_url="http://127.0.0.1:1234/v1",
                            api_key="lmstudio", model="tiny-3b", _interrupt_requested=False,
                            _config_context_length=None, _touch_activity=touched.append)
    return agent, touched


@pytest.fixture
def turn_env(monkeypatch, watcher):
    monkeypatch.setenv("HERMES_LMSTUDIO_READ_PROGRESS", "1")
    monkeypatch.setattr(rw, "_WATCHER", watcher)
    monkeypatch.setattr(lp, "is_lmstudio_route", lambda agent: True)
    monkeypatch.setattr(lp, "_model_entry", lambda agent: {
        "key": "tiny-3b", "display_name": "Tiny 3B", "loaded_instances": [{"id": "tiny-3b:2"}]})
    monkeypatch.setattr(lp, "MIN_INTERVAL_S", 0.0)


def test_the_read_phase_carries_real_percentages_and_keeps_the_stream_alive(turn_env, popen):
    rec = _Recorder()
    agent, touched = _agent()
    stream = SimpleNamespace(last_chunk_time={"t": 0.0})
    with lp.turn_scope(rec):
        call = lp.begin_call(agent, liveness=stream)
        proc = popen.procs[0]
        proc.write(_line("tiny-3b:2", "30"))   # instance id
        proc.write(_line("tiny-3b", "75"))     # model key
        assert _wait_for(lambda: len(rec.events) == 3)
        lp.first_chunk(call)
        proc.write(_line("tiny-3b", "90"))     # after the first token: ignored
        time.sleep(0.05)
        lp.finish_call(call)
    assert rec.events == [("read", 0.0, "Tiny 3B"), ("read", 0.3, "Tiny 3B"),
                          ("read", 0.75, "Tiny 3B"), ("read", 1.0, "Tiny 3B")]
    assert stream.last_chunk_time["t"] > 0.0  # the stale detector saw the read moving
    assert touched == ["reading the prompt", "reading the prompt"]
    assert call.subscription is None and rw._WATCHER._subs == []


def test_a_100_percent_line_does_not_end_the_read_early(turn_env, popen):
    rec = _Recorder()
    agent, _ = _agent()
    with lp.turn_scope(rec):
        call = lp.begin_call(agent)
        popen.procs[0].write(_line("tiny-3b", "100.0"))
        popen.procs[0].write(_line("tiny-3b", "0.0"))
        time.sleep(0.1)
        assert rec.events == [("read", 0.0, "Tiny 3B")]
        lp.first_chunk(call)
    assert rec.events[-1] == ("read", 1.0, "Tiny 3B")


def test_a_call_that_fails_before_its_first_chunk_stops_listening(turn_env, popen):
    agent, _ = _agent()
    with lp.turn_scope(_Recorder()):
        call = lp.begin_call(agent)
        assert len(watcher_subs := rw._WATCHER._subs) == 1
        lp.finish_call(call)
    assert watcher_subs == []


def test_a_remote_lm_studio_is_never_watched(turn_env, popen):
    agent, _ = _agent()
    agent.base_url = "http://192.168.1.20:1234/v1"
    with lp.turn_scope(_Recorder()):
        call = lp.begin_call(agent)
    assert call is not None and call.subscription is None and popen.procs == []
