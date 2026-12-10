"""The tag in a chat: what the transcript gets, what a busy chat defers, what clients are told."""

import asyncio
import threading
from types import SimpleNamespace

import pytest

import hermes_state
from gateway.selfbuild import chat
from gateway.selfbuild.beads import Beads
from gateway.selfbuild.service import SelfBuildService
from gateway.selfbuild.settings import parse_settings

class Peer:
    """A connected client: records the frames written to it."""

    def __init__(self, skin_home=None, broken=False):
        self.frames, self.skin_home, self.broken = [], skin_home, broken

    def write(self, frame):
        if self.broken:
            raise OSError("peer gone")
        self.frames.append(frame)
        return True


FIX = {"write": {"feature.txt": "fixed\n"}, "summary": "- The picker keeps its rows."}


@pytest.fixture
def db(tmp_path):
    database = hermes_state.SessionDB(db_path=tmp_path / "state.db")
    database.create_session("chat-1", source="app", model="m")
    database.set_session_title("chat-1", "Trip planning")
    database.append_message("chat-1", "user", "the model picker flickers when I scroll")
    database.append_message("chat-1", "assistant", "That sounds like a recomposition problem.")
    database.create_session("chat-2", source="app", model="m")
    yield database
    database.close()


@pytest.fixture
def service(world, db):
    return SelfBuildService(world.tmp / "home" / "selfbuild", home=world.tmp / "home",
                            settings=lambda: parse_settings(world.raw), beads=Beads(world.bd), llm=None,
                            db=lambda: db, spawn=lambda fn, *args: fn(*args), watch_pending=False)


def _rows(db, session_id="chat-1"):
    return [(m["role"], m["content"]) for m in db.get_messages_as_conversation(session_id)]


def test_tagged_message_leaves_the_request_and_one_reply_and_starts_no_turn(world, service, db):
    world.plan(FIX)
    reply = chat.handle_tagged(service, db, "@Hermes app: fix the flicker we just talked about",
                               session_id="chat-1", key="adm-1")

    assert reply == "Filed hc-t1 (app). I'll tell you when a dev build is ready."
    assert _rows(db)[-2:] == [("user", "@Hermes app: fix the flicker we just talked about"), ("assistant", reply)]
    run = service.list()["runs"][0]
    assert run["origin"] == {"session_id": "chat-1", "session_title": "Trip planning", "platform": "app",
                             "project_name": None}
    context = (service.store.run_dir(run["id"]) / "context.md").read_text()
    assert "the model picker flickers when I scroll" in context and "recomposition problem" in context
    # The same queued message, seen again when its turn in the queue comes: nothing new.
    assert chat.handle_tagged(service, db, "@Hermes app: fix the flicker we just talked about",
                              session_id="chat-1", key="adm-1") == reply
    assert len(service.list()["runs"]) == 1 and len(_rows(db)) == 4


def test_rows_wait_while_a_turn_runs_and_land_in_order_after_it(world, service, db):
    world.plan(FIX)
    assert db.try_acquire_session_turn_lease("chat-1", "turn-1")
    reply = chat.handle_tagged(service, db, "@Hermes app: fix the flicker", session_id="chat-1", key="adm-2")

    assert service.list()["runs"][0]["state"] == "ready"  # the run did not wait for the turn
    assert len(_rows(db)) == 2 and chat.flush_rows(service, db) == 2
    db.release_session_turn_lease("chat-1", "turn-1")
    assert chat.flush_rows(service, db) == 0
    assert _rows(db)[-2:] == [("user", "@Hermes app: fix the flicker"), ("assistant", reply)]
    assert chat.flush_rows(service, db) == 0 and len(_rows(db)) == 4


def test_reply_in_chat_answers_the_question_of_a_waiting_run(world, service, db):
    world.plan(FIX)
    asked = chat.handle_tagged(service, db, "@Hermes fix this issue I found", session_id="chat-2", key="m1")
    assert asked.startswith("Is this about the app or the gateway?")
    answered = chat.handle_tagged(service, db, "@Hermes app", session_id="chat-2", key="m2")
    assert answered == "Filed hc-t1 (app). I'll tell you when a dev build is ready."
    assert len(service.list()["runs"]) == 1 and service.list()["runs"][0]["state"] == "ready"
    # A full new request is a new run, not an answer.
    chat.handle_tagged(service, db, "@Hermes fix another thing I found", session_id="chat-2", key="m3")
    chat.handle_tagged(service, db, "@Hermes gateway: cron jobs run twice", session_id="chat-2", key="m4")
    assert len(service.list()["runs"]) == 3


def test_refused_start_is_said_in_the_reply(world, db):
    off = SelfBuildService(world.tmp / "home" / "selfbuild", settings=lambda: parse_settings({}), llm=None)
    assert "turned off" in chat.handle_tagged(off, db, "@Hermes app: x", session_id="chat-1")
    assert len(_rows(db)) == 2


class _Runner:
    def __init__(self, session_id, owner=True):
        self._owner = owner
        self.session_authority = None
        self.async_session_store = SimpleNamespace(get_or_create_session=self._session)
        self._session_id = session_id

    async def _session(self, source):
        return SimpleNamespace(session_id=self._session_id)

    def _resume_caller_is_admin(self, source):
        return self._owner


def _event(text, internal=False):
    source = SimpleNamespace(platform=SimpleNamespace(value="telegram"), chat_id="42", profile=None)
    return SimpleNamespace(text=text, internal=internal, message_id="77", source=source)


def test_intercept_takes_the_owners_tag_and_leaves_everything_else(world, service, db, monkeypatch):
    world.plan(FIX)
    monkeypatch.setattr(chat, "service_for", lambda authority=None: service)
    monkeypatch.setattr(chat, "_authority", lambda runner: SimpleNamespace(db=db))

    def run(text, **kwargs):
        event = _event(text, kwargs.pop("internal", False))
        return asyncio.run(chat.intercept(_Runner("chat-1", **kwargs), event, event.source))

    assert run("the picker flickers, @Hermes can you look") is None
    assert run("```\n@Hermes app: x\n```") is None
    assert run("/new") is None
    assert run("@Hermes app: someone else asks", owner=False) is None
    assert run("@Hermes app: a synthetic event", internal=True) is None
    assert service.list()["runs"] == [] and len(_rows(db)) == 2

    assert run("@Hermes app: fix the flicker") == "Filed hc-t1 (app). I'll tell you when a dev build is ready."
    assert service.store.find_run(_message_key="telegram:42:77")["bead_id"] == "hc-t1"


def test_intercept_is_off_with_the_feature(world, db, monkeypatch):
    off = SelfBuildService(world.tmp / "home" / "selfbuild", settings=lambda: parse_settings({}), llm=None)
    monkeypatch.setattr(chat, "service_for", lambda authority=None: off)
    monkeypatch.setattr(chat, "_authority", lambda runner: SimpleNamespace(db=db))
    event = _event("@Hermes app: fix the flicker")
    assert asyncio.run(chat.intercept(_Runner("chat-1"), event, event.source)) is None
    assert len(_rows(db)) == 2


def test_prefile_files_a_queued_message_before_its_turn_comes(world, service, db, monkeypatch):
    world.plan(FIX)
    monkeypatch.setattr(chat, "service_for", lambda authority=None: service)
    done = threading.Event()
    service.add_listener(lambda event: done.set() if event["run"]["state"] == "ready" else None)
    authority = SimpleNamespace(db=db)

    chat.prefile(authority, "chat-1", "just a normal message", "adm-8")
    chat.prefile(authority, "chat-1", ["not", "text"], "adm-8")
    assert service.list()["runs"] == []
    chat.prefile(authority, "chat-1", "@Hermes app: fix the flicker", "adm-9")

    assert done.wait(30)
    assert service.store.find_run(_message_key="adm-9")["origin"]["session_id"] == "chat-1"


def test_notices_reach_a_closed_chat_as_one_assistant_row(world, service, db, monkeypatch):
    world.plan(FIX)
    chat.handle_tagged(service, db, "@Hermes app: fix the flicker", session_id="chat-1", key="adm-3")
    monkeypatch.setattr(chat, "_notice_route", lambda authority, session_id: ("transcript", None))
    authority = SimpleNamespace(db=db)

    assert chat.deliver_notices(None, authority, service) == []
    chat.flush_rows(service, db)
    assert _rows(db)[-1] == ("assistant", "Dev build ready: Fix the flicker (hc-t1). Review it in Improvements.")
    chat.deliver_notices(None, authority, service)
    chat.flush_rows(service, db)
    assert len(_rows(db)) == 5 and service.store.docs("notices") == []


def test_notice_goes_to_a_viewer_as_a_keyed_notification(world, service, db, monkeypatch):
    world.plan({"write": {"bad.txt": "x"}, "summary": "- a"}, {"summary": "- b"})
    chat.handle_tagged(service, db, "@Hermes app: fix the flicker", session_id="chat-1", key="adm-4")
    published = []
    stream = SimpleNamespace(publish=lambda sid, payload, event_type: published.append((sid, payload, event_type)) or True)
    monkeypatch.setattr(chat, "_notice_route",
                        lambda authority, session_id: ("viewer", ("chat-1", SimpleNamespace(event_stream=stream))))

    chat.deliver_notices(None, SimpleNamespace(db=db), service)

    (sid, payload, event_type), = published
    assert (sid, event_type, payload["kind"]) == ("chat-1", "notification.show", "sticky")
    assert payload["text"].startswith("Self-build failed: Fix the flicker (hc-t1):") and payload["key"] == payload["id"]
    assert service.store.docs("notices") == []


def test_event_goes_to_every_client_of_the_profile_with_the_origin_session(world, service, db, monkeypatch):
    from tui_gateway import server
    from tui_gateway import contracts
    world.plan(FIX)
    mine, theirs = Peer(str(world.tmp / "home")), Peer(str(world.tmp / "elsewhere"))
    monkeypatch.setattr(server, "_live_transports", {mine, theirs, Peer(broken=True)})
    frames, other = mine.frames, theirs.frames
    service.add_listener(lambda event: chat.broadcast(service, event))

    chat.handle_tagged(service, db, "@Hermes app: fix the flicker", session_id="chat-1", key="adm-5")
    service.start("@Hermes app: typed in Improvements")

    assert other == [] and [f["params"]["payload"]["run"]["state"] for f in frames[:2]] == ["filing", "filing"]
    with_chat = [f for f in frames if f["params"].get("session_id") == "chat-1"]
    without = [f for f in frames if "session_id" not in f["params"]]
    assert with_chat and without and len(with_chat) + len(without) == len(frames)
    assert with_chat[-1]["params"]["payload"]["run"]["build"]["id"] == "app-dev-0001"
    for frame in frames:
        assert frame["method"] == "event" and frame["params"]["type"] == "selfbuild.run"
        contracts.EVENTS["selfbuild.run"].payload.model_validate(frame["params"]["payload"])


def test_changes_another_process_made_are_pumped_to_this_process_clients(world, service, db, monkeypatch):
    from tui_gateway import server
    peer = Peer()
    frames = peer.frames
    monkeypatch.setattr(server, "_live_transports", {peer})
    world.plan(FIX)
    cursor = service.store.last_seq()
    service.start("@Hermes app: made here")
    assert chat.pump_once(service, cursor) == service.store.last_seq() and frames == []  # ours: already sent

    monkeypatch.setattr("gateway.selfbuild.store.PROCESS_TOKEN", "another-process")
    run = service.store.create_run({"request": "@Hermes app: made by the dashboard", "state": "working"})
    service.store.update_run(run["id"], phase_text="Working")
    cursor = chat.pump_once(service, cursor)

    assert cursor == service.store.last_seq() and len(frames) == 1
    assert frames[0]["params"]["payload"]["run"]["id"] == run["id"]
