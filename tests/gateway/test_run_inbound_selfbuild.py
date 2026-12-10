"""``GatewayRunner._handle_message`` and the ``@Hermes`` tag: a tagged message is answered before
admission, the busy path and slash commands, so it never starts a turn and never interrupts one;
every other message goes on exactly as before."""

import asyncio
from types import SimpleNamespace

import pytest

import hermes_state
from gateway.platforms.event import MessageEvent, MessageType
from gateway.run import GatewayRunner
from gateway.selfbuild import chat
from gateway.selfbuild.beads import Beads
from gateway.selfbuild.service import SelfBuildService
from gateway.selfbuild.settings import parse_settings
from tests.gateway.selfbuild.conftest import make_world


@pytest.fixture
def world(tmp_path):
    return make_world(tmp_path)


FIX = {"write": {"feature.txt": "fixed\n"}, "summary": "- The picker keeps its rows."}


class Runner(GatewayRunner):
    """The real ``_handle_message`` over recorded stand-ins for everything after the tag check."""

    def __init__(self, busy=False):
        self.reached, self.busy = [], busy

    @property
    def async_session_store(self):
        return SimpleNamespace(get_or_create_session=self._session)

    async def _session(self, source):
        return SimpleNamespace(session_id="chat-1")

    async def _hm_admit_event(self, event):
        return event, event.source, False

    def _hm_estop_gate(self, event, source, is_internal):
        return None

    def _session_key_for_source(self, source):
        return "key"

    def _hm_update_prompt_reply(self, event, key):
        self.reached.append("reply-intercepts")

    async def _hm_clarify_reply(self, event, source, key):
        return None

    async def _hm_slash_confirm_reply(self, event, key):
        return None

    async def _hm_authority_admission(self, event, source, key, is_internal):
        self.reached.append("admission")
        return False, None

    def _hm_evict_idle_stale_agent(self, key):
        return None

    def _is_session_running(self, key):
        return self.busy

    def _hm_evict_reaped_agent(self, key):
        return None

    async def _hm_handle_running_session_message(self, event, source, key):
        self.reached.append("interrupt-running-turn")
        return "busy"

    async def _hm_dispatch_idle_commands(self, event, source, key):
        self.reached.append("commands")
        return True, "handled as usual"

    def _resume_caller_is_admin(self, source):
        return True


@pytest.fixture
def chat_db(tmp_path):
    database = hermes_state.SessionDB(db_path=tmp_path / "state.db")
    database.create_session("chat-1", source="telegram", model="m")
    yield database
    database.close()


@pytest.fixture
def service(world, chat_db, monkeypatch):
    service = SelfBuildService(world.tmp / "home" / "selfbuild", home=world.tmp / "home",
                               settings=lambda: parse_settings(world.raw), beads=Beads(world.bd), llm=None,
                               db=lambda: chat_db, spawn=lambda fn, *args: fn(*args), watch_pending=False)
    monkeypatch.setattr(chat, "service_for", lambda authority=None: service)
    monkeypatch.setattr(chat, "_authority", lambda runner: SimpleNamespace(db=chat_db))
    return service


def _event(text):
    source = SimpleNamespace(platform=SimpleNamespace(value="telegram"), chat_id="42", profile=None)
    return MessageEvent(text=text, message_type=MessageType.TEXT, source=source, message_id="m1")


@pytest.mark.parametrize("busy", [False, True])
def test_tagged_message_is_filed_without_a_turn_whether_or_not_the_session_is_busy(world, service, chat_db, busy):
    world.plan(FIX)
    runner = Runner(busy=busy)

    reply = asyncio.run(runner._handle_message(_event("@Hermes app: the model picker flickers")))

    assert reply == "Filed hc-t1 (app). I'll tell you when a dev build is ready."
    assert runner.reached == []  # no admission, no interrupt of the running turn, no command dispatch
    rows = [(m["role"], m["content"]) for m in chat_db.get_messages_as_conversation("chat-1")]
    assert rows == [("user", "@Hermes app: the model picker flickers"), ("assistant", reply)]
    assert service.list()["runs"][0]["origin"]["session_id"] == "chat-1"


@pytest.mark.parametrize("text", ["hello there", "/new", "tell @Hermes to fix it", "```\n@Hermes app: x\n```"])
def test_other_messages_go_on_as_before(service, chat_db, text):
    runner = Runner()
    assert asyncio.run(runner._handle_message(_event(text))) == "handled as usual"
    assert runner.reached == ["reply-intercepts", "admission", "commands"]
    assert service.list()["runs"] == [] and chat_db.get_messages_as_conversation("chat-1") == []


def test_running_turn_is_not_interrupted_by_a_tag_but_is_by_plain_text(world, service):
    world.plan(FIX)
    runner = Runner(busy=True)
    asyncio.run(runner._handle_message(_event("@Hermes app: the model picker flickers")))
    assert "interrupt-running-turn" not in runner.reached
    asyncio.run(runner._handle_message(_event("stop that")))
    assert runner.reached[-1] == "interrupt-running-turn"
