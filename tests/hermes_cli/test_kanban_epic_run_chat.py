"""The originating chat controls its epic run (hermes-agent-dkt.26, task 5.1).

Spec: beads-epic-runner, design Decision 14; requirements "The originating chat controls the
run" and "Questions and messages are durable and consumed once".
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes_cli import kanban as kc
from hermes_cli import kanban_chat_threads as chat_threads
from hermes_cli import kanban_db as kb
from hermes_cli import kanban_db_connect as kbc
from hermes_cli import kanban_db_dispatch as kbd
from hermes_cli import kanban_epic_run_chat as chat
from hermes_cli import kanban_epic_runs as runs
from hermes_cli import kanban_run_admission as adm
from hermes_cli import kanban_run_cards as rc

pytestmark = pytest.mark.usefixtures("epic_beads_healthy")

CHAT = "chat-a"


@pytest.fixture
def kanban_home(tmp_path, monkeypatch, all_assignees_spawnable):
    home = tmp_path / ".hermes"
    home.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for var in ("HERMES_KANBAN_TASK", "HERMES_KANBAN_DB", "HERMES_KANBAN_RUN_ID", "HERMES_KANBAN_BOARD"):
        monkeypatch.delenv(var, raising=False)
    kb._INITIALIZED_PATHS.clear()
    kb.init_db()
    return home


@pytest.fixture
def conn(kanban_home):
    c = kbc.connect()
    try:
        yield c
    finally:
        c.close()


@pytest.fixture
def chat_phase():
    """Install the answer phase for one test; restore the registries afterwards."""
    saved_phases, saved_consumers = dict(runs._PHASES), dict(chat._CONSUMERS)
    chat.install()
    try:
        yield
    finally:
        runs._PHASES.clear()
        runs._PHASES.update(saved_phases)
        chat._CONSUMERS.clear()
        chat._CONSUMERS.update(saved_consumers)


def _run(conn, home, issues=("bd-1",), *, session_id=CHAT):
    run_id = runs.create_run(conn, epic_id="bd-epic", terms={"width_limit": 2},
                             origin={"session_id": session_id, "home": str(home)})
    with kb.write_txn(conn):
        for issue_id in issues:
            conn.execute("INSERT INTO epic_run_requirements (run_id, issue_id, title, created_at, updated_at) "
                         "VALUES (?, ?, ?, 1, 1)", (run_id, issue_id, issue_id))
    cards = {}
    for i, issue_id in enumerate(issues):
        adm.set_requirement_scope(conn, run_id, issue_id, [f"src/{i}"])
        cards[issue_id] = rc.create_run_card(conn, run_id=run_id, issue_id=issue_id, title=issue_id,
                                             assignee="alice")
    return run_id, cards


def _claim(conn, tid):
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status='ready' WHERE id=?", (tid,))
    assert kb.claim_task(conn, tid, claimer="worker") is not None


def _park_with_question(conn, tid, reason):
    """Block a run card twice for one reason: it stays blocked with a durable question."""
    _claim(conn, tid)
    assert kb.block_task(conn, tid, reason=reason, kind="needs_input")
    assert kb.unblock_task(conn, tid)
    _claim(conn, tid)
    assert kb.block_task(conn, tid, reason=reason, kind="needs_input")
    assert kb.get_task(conn, tid).status == "blocked"


def _epic(home, args, **kw):
    return chat.run_command(args, session_ids=kw.pop("session_ids", {CHAT}), home=str(home),
                            boards=[("default", kb.kanban_db_path())], **kw)


def _two_questions(conn, home):
    run_id, cards = _run(conn, home, ("bd-1", "bd-2"))
    _park_with_question(conn, cards["bd-1"], "needs the staging password")
    _park_with_question(conn, cards["bd-2"], "which region?")
    q1, q2 = chat.pending_questions(conn, run_id)
    return run_id, cards, q1, q2


# --------------------------------------------------------------------------
# Acceptance: two pending questions and a bare "yes" produce a numbered choice
# --------------------------------------------------------------------------

def test_two_pending_questions_and_a_bare_yes_produce_a_numbered_choice(conn, kanban_home):
    run_id, _cards, q1, q2 = _two_questions(conn, kanban_home)

    reply = _epic(kanban_home, "answer yes")

    assert "2 questions are waiting" in reply and "Which one" in reply
    assert f"#{q1['id']} (issue bd-1): " in reply and f"#{q2['id']} (issue bd-2): " in reply
    assert "/epic answer <number>" in reply
    # Nothing was guessed: both questions are still pending.
    assert [q["status"] for q in runs.list_questions(conn, run_id)] == ["pending", "pending"]

    # Answering by number applies exactly that question.
    reply = _epic(kanban_home, f"answer {q2['id']} eu-west")
    assert f"question #{q2['id']} (issue bd-2)" in reply
    rows = {q["id"]: q for q in runs.list_questions(conn, run_id)}
    assert rows[q1["id"]]["status"] == "pending"
    assert (rows[q2["id"]]["status"], rows[q2["id"]]["answer"]) == ("answered", "eu-west")
    # With one question left, a bare answer is accepted.
    assert f"question #{q1['id']}" in _epic(kanban_home, "answer yes")


# --------------------------------------------------------------------------
# Acceptance: a replayed answer applies once
# --------------------------------------------------------------------------

def test_a_replayed_answer_applies_once_and_resumes_only_its_issue(conn, kanban_home, chat_phase):
    run_id, cards, q1, q2 = _two_questions(conn, kanban_home)

    first = _epic(kanban_home, f"answer {q1['id']} use the vault copy", reply_key="local:chat-a:m1")
    replay = _epic(kanban_home, f"answer {q1['id']} use the vault copy", reply_key="local:chat-a:m1")

    assert first.startswith("Answer recorded")
    assert "already answered" in replay and "changed nothing" in replay
    assert [e["kind"] for e in runs.list_events(conn, run_id)].count("question_answered") == 1

    # The run step consumes the answer once, and only bd-1's card resumes.
    for _ in range(2):
        runs.run_step(conn)
    assert kb.get_task(conn, cards["bd-1"]).status == "ready"
    assert kb.get_task(conn, cards["bd-2"]).status == "blocked"
    comments = [c.body for c in kb.list_comments(conn, cards["bd-1"])]
    assert comments == [f"Answer to question #{q1['id']}: use the vault copy"]
    assert not kb.list_comments(conn, cards["bd-2"])
    q = {r["id"]: r for r in runs.list_questions(conn, run_id)}
    assert q[q1["id"]]["status"] == "consumed" and q[q1["id"]]["consumed_at"]
    assert q[q2["id"]]["status"] == "pending"
    assert [e["kind"] for e in runs.list_events(conn, run_id)].count("question_consumed") == 1

    # A replay after consumption still applies nothing, and the card is not touched again.
    assert "already answered" in _epic(kanban_home, f"answer {q1['id']} use the vault copy",
                                       reply_key="local:chat-a:m1")
    runs.run_step(conn)
    assert len(kb.list_comments(conn, cards["bd-1"])) == 1


def test_a_replayed_bare_reply_never_answers_a_newer_question(conn, kanban_home):
    """A bare reply delivered again after a new question arrived finds its reply key and applies nothing."""
    run_id, cards = _run(conn, kanban_home, ("bd-1", "bd-2"))
    _park_with_question(conn, cards["bd-1"], "needs the staging password")
    assert "Answer recorded" in _epic(kanban_home, "answer yes", reply_key="telegram:42:7")
    _park_with_question(conn, cards["bd-2"], "which region?")

    assert "already answered" in _epic(kanban_home, "answer yes", reply_key="telegram:42:7")
    assert [q["status"] for q in runs.list_questions(conn, run_id)] == ["answered", "pending"]


# --------------------------------------------------------------------------
# Acceptance: pause refuses every claim path
# --------------------------------------------------------------------------

def test_pause_from_the_chat_refuses_every_claim_path_until_resume(conn, kanban_home):
    run_id, cards = _run(conn, kanban_home, ("bd-1", "bd-2", "bd-3"))
    ready, review, cli = cards["bd-1"], cards["bd-2"], cards["bd-3"]
    with kb.write_txn(conn):
        conn.execute("UPDATE tasks SET status = 'review' WHERE id = ?", (review,))

    reply = _epic(kanban_home, "pause")
    assert "is paused" in reply and "No new work is admitted" in reply
    assert runs.get_run(conn, run_id)["status"] == "paused"
    assert "already paused" in _epic(kanban_home, "pause")

    spawned: list = []
    kbd.dispatch_once(conn, spawn_fn=lambda task, workspace, board=None: spawned.append(task.id))
    assert spawned == []                                           # dispatcher tick and dashboard "dispatch now"
    assert kb.claim_task(conn, ready) is None                      # any external lane through claim_task
    assert kb.claim_review_task(conn, review) is None              # the review lane
    assert "paused" in kc.run_slash(f"claim {cli}")                # `hermes kanban claim`
    assert {kb.get_task(conn, t).status for t in (ready, cli)} == {"ready"}
    assert kb.get_task(conn, review).status == "review"
    assert "paused" in chat.format_status(chat.chat_status(conn, run_id))

    resumed = _epic(kanban_home, "resume")
    # Resume wakes the run step itself (hermes-agent-dkt.61), so it does not promise a tick.
    assert "active again" in resumed and "within seconds" in resumed and "tick" not in resumed
    assert kb.claim_task(conn, ready) is not None


def test_another_chat_cannot_see_or_control_the_run(conn, kanban_home):
    run_id, _cards = _run(conn, kanban_home)
    assert _epic(kanban_home, "pause", session_ids={"chat-b"}) == "This chat has no unfinished epic run."
    assert runs.get_run(conn, run_id)["status"] == "active"
    # The same session id in another profile home is another chat.
    other_home = kanban_home.parent / "other"
    other_home.mkdir()
    assert "no unfinished epic run" in _epic(other_home, "status")


# --------------------------------------------------------------------------
# status
# --------------------------------------------------------------------------

def test_status_shows_writers_waiting_reason_overlap_questions_and_beads(conn, kanban_home):
    run_id, cards = _run(conn, kanban_home, ("bd-1", "bd-2", "bd-3"))
    _park_with_question(conn, cards["bd-3"], "needs the staging password")
    _claim(conn, cards["bd-1"])
    with kb.write_txn(conn):  # bd-2 overlaps bd-1's scope, so it waits on scope_overlap
        conn.execute("UPDATE epic_run_requirements SET scope = ? WHERE issue_id = 'bd-2'", (json.dumps(["src/0"]),))

    reply = _epic(kanban_home, "status")

    assert f"Run {run_id} (epic bd-epic) is active." in reply
    assert "Writers: 1 of 2; peak overlap 1." in reply
    assert f"bd-1 (card {cards['bd-1']}, attempt" in reply and "heartbeat" in reply
    assert "Next: bd-2 waits on scope_overlap" in reply
    # Blocked twice behind a question is not parking (hermes-agent-dkt.68): it waits on the owner.
    assert "Parked: none." in reply and "Done: none." in reply
    assert f"Blocked, waiting on you: bd-3 (card {cards['bd-3']})." in reply
    assert "Open questions: 1" in reply and "(issue bd-3): " in reply
    assert "Beads: " in reply and "Last receipt: none yet." in reply


def test_runs_are_named_when_a_chat_has_more_than_one(conn, kanban_home):
    first, _ = _run(conn, kanban_home)
    second = runs.create_run(conn, epic_id="bd-other", origin={"session_id": CHAT, "home": str(kanban_home)})
    reply = _epic(kanban_home, "status")
    assert "more than one" in reply and first in reply and second in reply
    assert f"Run {second} (epic bd-other)" in _epic(kanban_home, f"status {second}")
    assert "is paused" in _epic(kanban_home, f"pause {second}")
    assert runs.get_run(conn, first)["status"] == "active"


# --------------------------------------------------------------------------
# Durable messages with stable IDs
# --------------------------------------------------------------------------

def test_each_question_records_one_message_with_a_stable_id(conn, kanban_home):
    run_id, cards = _run(conn, kanban_home)
    _park_with_question(conn, cards["bd-1"], "needs the staging password")
    (q,) = runs.list_questions(conn, run_id)
    assert (q["task_id"], q["issue_id"]) == (cards["bd-1"], "bd-1")
    with kb.write_txn(conn):  # recording the same question again adds no message
        runs.record_question(conn, run_id, q["question_key"], "again")
    (message,) = chat.undelivered_messages(conn, str(kanban_home))
    assert message["message_id"] == f"{run_id}:question:{q['id']}"
    assert message["session_id"] == CHAT and f"#{q['id']}" in message["body"]
    assert f"/epic answer {q['id']}" in message["body"]


def test_restart_between_delivery_and_acknowledgement_shows_the_message_once(conn, kanban_home, monkeypatch):
    """The gateway publishes, then dies before recording the acknowledgement. The next process
    publishes the same message ID again; the chat keys messages by that ID, so it shows one."""
    from gateway import epic_run_chat as delivery
    from gateway.session_events import SessionEvents

    run_id, cards = _run(conn, kanban_home)
    _park_with_question(conn, cards["bd-1"], "needs the staging password")
    monkeypatch.setattr(delivery, "_boards", lambda: [("default", kb.kanban_db_path())])
    frames: list = []

    def gateway_process():
        live = SimpleNamespace(event_stream=SessionEvents(), subscribers={"viewer": object()})
        live.event_stream.observers.add(frames.append)  # what the chat's viewer is shown
        authority = SimpleNamespace(profile_id=str(kanban_home), sessions={CHAT: live}, db=None, runner=None)
        return SimpleNamespace(session_authority=authority)

    real_ack = chat.mark_delivered
    monkeypatch.setattr(chat, "mark_delivered", lambda conn, message_id: False)  # dies before the ack
    assert delivery.deliver_run_messages(gateway_process()) == 0
    monkeypatch.setattr(chat, "mark_delivered", real_ack)
    after_restart = gateway_process()
    assert delivery.deliver_run_messages(after_restart) == 1
    assert delivery.deliver_run_messages(after_restart) == 0  # acknowledged: never again

    shown = [f["params"]["payload"] for f in frames if f["params"]["type"] == "notification.show"]
    (q,) = runs.list_questions(conn, run_id)
    message_id = f"{run_id}:question:{q['id']}"
    assert [p["key"] for p in shown] == [message_id, message_id]
    assert all(p["id"] == message_id and p["text"] == shown[0]["text"] for p in shown)
    chat_view = {p["key"]: p["text"] for p in shown}  # the receiving chat removes duplicates by ID
    assert list(chat_view) == [message_id]
    row = conn.execute("SELECT status, attempts FROM epic_run_messages WHERE message_id = ?",
                       (message_id,)).fetchone()
    assert (row["status"], row["attempts"]) == ("delivered", 2)
    assert runs.list_questions(conn, run_id)[0]["delivered_at"]


def test_a_message_waits_while_no_viewer_is_connected_and_the_chat_is_unknown_here(conn, kanban_home, monkeypatch):
    from gateway import epic_run_chat as delivery
    from gateway.session_events import SessionEvents

    _run_id, cards = _run(conn, kanban_home)
    _park_with_question(conn, cards["bd-1"], "needs the staging password")
    monkeypatch.setattr(delivery, "_boards", lambda: [("default", kb.kanban_db_path())])
    nobody = SimpleNamespace(event_stream=SessionEvents(), subscribers={})
    authority = SimpleNamespace(profile_id=str(kanban_home), sessions={CHAT: nobody}, db=None, runner=None)
    assert delivery.deliver_run_messages(SimpleNamespace(session_authority=authority)) == 0
    assert len(chat.undelivered_messages(conn, str(kanban_home))) == 1


# --------------------------------------------------------------------------
# A chat nobody is viewing gets the message in its transcript (hermes-agent-dkt.53)
# --------------------------------------------------------------------------

@pytest.fixture
def state_db(kanban_home):
    from hermes_state import SessionDB
    db = SessionDB(db_path=kanban_home / "state.db")
    db.create_session(CHAT, source="api_server")
    try:
        yield db
    finally:
        db.close()


def _app_gateway(kanban_home, db, *, sessions=None, origin=None):
    """A gateway process for this profile with the chat's stored history in ``db``: no live viewer
    unless ``sessions`` names one, and the session store routing ``CHAT`` to ``origin``."""
    entry = SimpleNamespace(session_id=CHAT, origin=origin, transport_profile=None)
    store = SimpleNamespace(lookup_by_session_id=lambda sid: entry if sid == CHAT and origin else None)
    runner = SimpleNamespace(session_store=store, _delivery_adapter_for=lambda source: _FakeAdapter([]))
    runner.session_authority = SimpleNamespace(profile_id=str(kanban_home), sessions=sessions or {}, db=db,
                                               runner=runner)
    return runner


def _transcript_rows(db, message_id):
    return [m for m in db.get_messages(CHAT)
            if (m.get("display_metadata") or {}).get("epic_run_message") == message_id]


def test_a_receipt_reaches_a_chat_with_no_viewer_once_across_a_restart(conn, kanban_home, monkeypatch, state_db):
    """API-server session, nobody viewing (7.1). The receipt lands in the chat's transcript as one
    assistant row; a gateway that dies after writing it but before the acknowledgement leaves the
    message pending, and the next process acknowledges it without writing a second row."""
    from gateway import epic_run_chat as delivery
    from gateway.config import Platform
    from gateway.session import SessionSource
    run_id, _cards = _run(conn, kanban_home)
    monkeypatch.setattr(delivery, "_boards", lambda: [("default", kb.kanban_db_path())])
    with kb.write_txn(conn):
        message_id, _ = runs.record_message(conn, run_id, "receipt", "Delivered: PR #7, staging rev abc123.",
                                            kind="receipt")
    api = SessionSource(platform=Platform.API_SERVER, chat_id=CHAT, chat_type="dm")

    real_ack = chat.mark_delivered
    monkeypatch.setattr(chat, "mark_delivered", lambda conn, message_id: False)  # dies before the ack
    assert _deliver_all(_app_gateway(kanban_home, state_db, origin=api)) == (0, 0)
    assert len(_transcript_rows(state_db, message_id)) == 1
    assert chat.undelivered_messages(conn, str(kanban_home))  # not acknowledged

    monkeypatch.setattr(chat, "mark_delivered", real_ack)
    after_restart = _app_gateway(kanban_home, state_db, origin=api)
    assert _deliver_all(after_restart) == (1, 0)
    assert _deliver_all(after_restart) == (0, 0)  # acknowledged: never again
    (row,) = _transcript_rows(state_db, message_id)
    assert row["role"] == "assistant" and row["content"] == "Delivered: PR #7, staging rev abc123."
    assert row["display_metadata"]["epic_run"] == {"run_id": run_id, "kind": "receipt"}
    assert _send_row(conn, message_id) is None  # never offered to the API adapter as a platform send
    msg = conn.execute("SELECT status, attempts, delivered_at FROM epic_run_messages WHERE message_id = ?",
                       (message_id,)).fetchone()
    assert (msg["status"], msg["attempts"]) == ("delivered", 2) and msg["delivered_at"]


def test_an_app_chat_whose_viewer_left_gets_the_question_in_its_transcript(conn, kanban_home, monkeypatch,
                                                                            state_db):
    """The live session is still mounted but nobody is attached: no frame, one transcript row."""
    from gateway import epic_run_chat as delivery
    from gateway.session_events import SessionEvents
    _run_id, q, message_id = _question_message(conn, kanban_home, monkeypatch)
    frames = []
    left = SimpleNamespace(event_stream=SessionEvents(), subscribers={})
    left.event_stream.observers.add(frames.append)  # an API run projection: not a viewer
    assert _deliver_all(_app_gateway(kanban_home, state_db, sessions={CHAT: left})) == (1, 0)
    assert frames == []
    (row,) = _transcript_rows(state_db, message_id)
    assert f"/epic answer {q['id']}" in row["content"]


def test_a_live_viewer_gets_the_frame_and_the_transcript_stays_untouched(conn, kanban_home, monkeypatch, state_db):
    from gateway import epic_run_chat as delivery
    from gateway.session_events import SessionEvents
    _run_id, _q, message_id = _question_message(conn, kanban_home, monkeypatch)
    frames = []
    viewed = SimpleNamespace(event_stream=SessionEvents(), subscribers={"viewer": object()})
    viewed.event_stream.observers.add(frames.append)
    runner = _app_gateway(kanban_home, state_db, sessions={CHAT: viewed})
    assert _deliver_all(runner) == (1, 0)
    assert _deliver_all(runner) == (0, 0)
    shown = [f["params"]["payload"] for f in frames if f["params"]["type"] == "notification.show"]
    assert [p["key"] for p in shown] == [message_id]
    assert _transcript_rows(state_db, message_id) == []


def test_a_chat_mid_turn_refuses_the_row_and_the_message_waits(conn, kanban_home, monkeypatch, state_db):
    from gateway import epic_run_chat as delivery
    _run_id, _q, message_id = _question_message(conn, kanban_home, monkeypatch)
    holder = "pid=1:other-turn"
    assert state_db.try_acquire_session_turn_lease(CHAT, holder)
    runner = _app_gateway(kanban_home, state_db)
    assert _deliver_all(runner) == (0, 0)
    assert _transcript_rows(state_db, message_id) == []
    assert chat.undelivered_messages(conn, str(kanban_home))
    state_db.release_session_turn_lease(CHAT, holder)
    assert _deliver_all(runner) == (1, 0)
    assert len(_transcript_rows(state_db, message_id)) == 1


def test_a_compressed_chat_gets_the_row_on_its_newest_segment(conn, kanban_home, monkeypatch, state_db):
    from gateway import epic_run_chat as delivery
    _run_id, _q, message_id = _question_message(conn, kanban_home, monkeypatch)
    state_db.create_session("chat-a-2", source="api_server", parent_session_id=CHAT)
    state_db.end_session(CHAT, "compression")
    assert state_db.get_compression_tip(CHAT) == "chat-a-2"
    assert _deliver_all(_app_gateway(kanban_home, state_db)) == (1, 0)
    rows = [m for m in state_db.get_messages("chat-a-2")
            if (m.get("display_metadata") or {}).get("epic_run_message") == message_id]
    assert len(rows) == 1 and _transcript_rows(state_db, message_id) == []


def test_epic_command_args_reads_only_an_epic_command():
    from gateway.epic_run_chat import epic_command_args
    assert epic_command_args("/epic status") == "status"
    assert epic_command_args("  /EPIC   answer 2 yes\nplease ") == "answer 2 yes\nplease"
    assert epic_command_args("/epic@hermes pause") == "pause"
    assert epic_command_args("/epic") == ""
    for other in ("/epicure", "/epic/status", "epic status", "what is /epic status?", None, [{"type": "text"}]):
        assert epic_command_args(other) is None


def test_a_peer_turn_in_an_api_chat_may_read_but_not_control(conn, kanban_home, monkeypatch):
    import asyncio
    from gateway import epic_run_chat as delivery
    run_id, _cards = _run(conn, kanban_home)
    monkeypatch.setattr(delivery, "_boards", lambda: [("default", kb.kanban_db_path())])
    runner = SimpleNamespace(session_authority=None)

    def epic(text, may_control):
        return asyncio.run(delivery.handle_session_epic_command(runner, CHAT, text, may_control=may_control))
    assert f"Run {run_id} (epic bd-epic) is active." in epic("/epic status", False)
    assert epic("/epic pause", False).startswith("Only this chat's owner")
    assert runs.get_run(conn, run_id)["status"] == "active"
    assert "is paused" in epic("/epic pause", True)
    assert runs.get_run(conn, run_id)["status"] == "paused"


# --------------------------------------------------------------------------
# Delivery to a messaging chat's platform (hermes-agent-dkt.42)
# --------------------------------------------------------------------------

class _FakeAdapter:
    """A messaging platform adapter that records what it was asked to send; it never reaches a
    real platform. ``refuse`` answers the next sends with ``SendResult(success=False)``."""

    def __init__(self, sent: list, refuse: int = 0):
        self.sent, self.refuse = sent, refuse

    async def send(self, chat_id, content, metadata=None):
        from gateway.platforms.base import SendResult
        if self.refuse:
            self.refuse -= 1
            return SendResult(success=False, error="flood wait")
        self.sent.append({"chat_id": chat_id, "text": content, "metadata": metadata})
        return SendResult(success=True, message_id=str(900 + len(self.sent)))


class _Crash(BaseException):
    """The gateway process dies: nothing after this point runs."""


def _gateway(kanban_home, origin, adapter, viewer_frames=None):
    """A gateway process whose session store routes the run's origin session ``CHAT`` to
    ``origin`` and whose ``adapter`` answers that chat."""
    from gateway.session_events import SessionEvents
    sessions = {}
    if viewer_frames is not None:  # an app viewer of the same session
        live = SimpleNamespace(event_stream=SessionEvents(), subscribers={"viewer": object()})
        live.event_stream.observers.add(viewer_frames.append)
        sessions[CHAT] = live
    entry = SimpleNamespace(session_id=CHAT, origin=origin, transport_profile=None)
    store = SimpleNamespace(lookup_by_session_id=lambda sid: entry if sid == CHAT else None)
    runner = SimpleNamespace(session_store=store, _delivery_adapter_for=lambda source: adapter)
    runner.session_authority = SimpleNamespace(profile_id=str(kanban_home), sessions=sessions, db=None,
                                               runner=runner)
    return runner


def _telegram(thread_id=None):
    from gateway.config import Platform
    from gateway.session import SessionSource
    return SessionSource(platform=Platform.TELEGRAM, chat_id="12345", chat_type="dm", user_id="777",
                         thread_id=thread_id)


def _deliver_all(runner):
    import asyncio
    from gateway import epic_run_chat as delivery
    viewers = delivery.deliver_run_messages(runner)
    return viewers, asyncio.run(delivery.deliver_platform_run_messages(runner))


def _question_message(conn, kanban_home, monkeypatch):
    from gateway import epic_run_chat as delivery
    run_id, cards = _run(conn, kanban_home)
    _park_with_question(conn, cards["bd-1"], "needs the staging password")
    monkeypatch.setattr(delivery, "_boards", lambda: [("default", kb.kanban_db_path())])
    (q,) = runs.list_questions(conn, run_id)
    return run_id, q, f"{run_id}:question:{q['id']}"


def _send_row(conn, message_id):
    return conn.execute("SELECT * FROM epic_run_message_sends WHERE message_id = ?", (message_id,)).fetchone()


def test_a_run_message_reaches_a_telegram_chat_once(conn, kanban_home, monkeypatch):
    run_id, q, message_id = _question_message(conn, kanban_home, monkeypatch)
    sent, frames = [], []
    runner = _gateway(kanban_home, _telegram(), _FakeAdapter(sent), viewer_frames=frames)
    assert _deliver_all(runner) == (0, 1)
    assert _deliver_all(runner) == (0, 0)  # acknowledged: never again

    (only,) = sent
    assert only["chat_id"] == "12345" and f"/epic answer {q['id']}" in only["text"]
    assert frames == []  # an app viewer of the chat does not take it in the platform's place
    row = conn.execute("SELECT status, attempts FROM epic_run_messages WHERE message_id = ?",
                       (message_id,)).fetchone()
    assert (row["status"], row["attempts"]) == ("delivered", 1)
    send = _send_row(conn, message_id)
    assert (send["platform"], send["chat_id"], send["state"], send["platform_message_id"]) == (
        "telegram", "12345", "sent", "901")
    assert runs.list_questions(conn, run_id)[0]["delivered_at"]


def test_a_telegram_topic_gets_the_message_in_its_thread(conn, kanban_home, monkeypatch):
    _run_id, _q, message_id = _question_message(conn, kanban_home, monkeypatch)
    sent = []
    runner = _gateway(kanban_home, _telegram(thread_id="42"), _FakeAdapter(sent))
    runner._thread_metadata_for_target = lambda platform, chat_id, thread_id, **kw: {"thread_id": thread_id}
    assert _deliver_all(runner) == (0, 1)
    assert sent[0]["metadata"]["thread_id"] == "42"
    assert _send_row(conn, message_id)["thread_id"] == "42"


@pytest.mark.parametrize("dies_in", ["note_sent", "mark_delivered"])
def test_a_restart_between_send_and_acknowledgement_does_not_resend(conn, kanban_home, monkeypatch, dies_in):
    """The platform took the message, then the gateway died before acknowledging it. The next
    process finds the claim and acknowledges the message without sending it again."""
    _run_id, _q, message_id = _question_message(conn, kanban_home, monkeypatch)
    sent = []
    real = getattr(chat, dies_in)

    def die(*_args, **_kw):
        raise _Crash()

    monkeypatch.setattr(chat, dies_in, die)
    with pytest.raises(_Crash):
        _deliver_all(_gateway(kanban_home, _telegram(), _FakeAdapter(sent)))
    assert len(sent) == 1
    assert chat.undelivered_messages(conn, str(kanban_home))  # not acknowledged

    monkeypatch.setattr(chat, dies_in, real)
    after_restart = _gateway(kanban_home, _telegram(), _FakeAdapter(sent))
    assert _deliver_all(after_restart) == (0, 1)
    assert _deliver_all(after_restart) == (0, 0)
    assert len(sent) == 1  # the chat saw it once
    assert chat.undelivered_messages(conn, str(kanban_home)) == []
    expected = "unconfirmed" if dies_in == "note_sent" else "sent"
    assert _send_row(conn, message_id)["state"] == expected


def test_a_refused_send_is_tried_again(conn, kanban_home, monkeypatch):
    _run_id, _q, message_id = _question_message(conn, kanban_home, monkeypatch)
    sent = []
    runner = _gateway(kanban_home, _telegram(), _FakeAdapter(sent, refuse=1))
    assert _deliver_all(runner) == (0, 0)
    assert sent == [] and _send_row(conn, message_id) is None  # nothing reached the chat: claim released
    assert _deliver_all(runner) == (0, 1)
    assert len(sent) == 1
    row = conn.execute("SELECT status, attempts FROM epic_run_messages WHERE message_id = ?",
                       (message_id,)).fetchone()
    assert (row["status"], row["attempts"]) == ("delivered", 2)


def test_a_message_waits_while_the_chat_bot_is_offline(conn, kanban_home, monkeypatch):
    _run_id, _q, message_id = _question_message(conn, kanban_home, monkeypatch)
    runner = _gateway(kanban_home, _telegram(), None)
    assert _deliver_all(runner) == (0, 0)
    assert _send_row(conn, message_id) is None
    assert len(chat.undelivered_messages(conn, str(kanban_home))) == 1


def test_an_app_chat_still_gets_the_message_through_its_viewers_only(conn, kanban_home, monkeypatch):
    from gateway.config import Platform
    from gateway.session import SessionSource
    _run_id, _q, message_id = _question_message(conn, kanban_home, monkeypatch)
    sent, frames = [], []
    app = SessionSource(platform=Platform.LOCAL, chat_id=CHAT, chat_type="dm")
    runner = _gateway(kanban_home, app, _FakeAdapter(sent), viewer_frames=frames)
    assert _deliver_all(runner) == (1, 0)
    assert sent == [] and _send_row(conn, message_id) is None
    shown = [f["params"]["payload"] for f in frames if f["params"]["type"] == "notification.show"]
    assert [p["key"] for p in shown] == [message_id]


# --------------------------------------------------------------------------
# Run cards appear in the originating chat's Threads
# --------------------------------------------------------------------------

def test_run_cards_link_to_the_chat_under_its_resolved_home(conn, kanban_home, tmp_path):
    """Threads compares the resolved profile home; a run whose origin names the home through a
    symlink still lists its cards in that chat."""
    alias = tmp_path / "profile-link"
    alias.symlink_to(kanban_home, target_is_directory=True)
    _run_id, cards = _run(conn, alias)
    linked = chat_threads.linked_tasks(conn, {CHAT}, str(kanban_home.resolve()))
    assert [tid for tid, _ in linked] == [cards["bd-1"]]


def test_an_answer_keeps_its_text_as_typed(conn, kanban_home):
    run_id, cards = _run(conn, kanban_home)
    _park_with_question(conn, cards["bd-1"], "needs the staging password")
    (q,) = chat.pending_questions(conn, run_id)
    assert "Answer recorded" in _epic(kanban_home, f"answer #{q['id']} use the vault copy\n  then retry")
    assert runs.list_questions(conn, run_id)[0]["answer"] == "use the vault copy\n  then retry"
