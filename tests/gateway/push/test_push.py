"""Push: the device registry, what counts as news, and the Firebase send."""

from __future__ import annotations

import json
import os
import stat

import pytest

from gateway.push.fcm import FAILED, SENT, UNREGISTERED, Fcm
from gateway.push.registry import BadDevice, Registry, signature_for
from gateway.push.service import PushService, Unavailable

TOKEN = "tok-" + "a" * 40


class Reply:
    def __init__(self, status_code=200, text="{}"):
        self.status_code, self.text = status_code, text


class Post:
    def __init__(self, *replies):
        self.replies, self.calls = list(replies), []

    def __call__(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.replies.pop(0) if self.replies else Reply()


def account(tmp_path, project="hermes-test"):
    path = tmp_path / "sa.json"
    path.write_text(json.dumps({"project_id": project}))
    return str(path)


def service(tmp_path, post=None, configured=True):
    fcm = Fcm(account(tmp_path) if configured else None, post=post or Post(), token=lambda: "access")
    return PushService(tmp_path / "home", fcm=fcm)


def run(state, error=None, run_id="sb_1"):
    return {"run": {"id": run_id, "state": state, "error": error}}


def wait(thread):
    assert thread is not None
    thread.join(5)


def test_only_states_that_concern_the_owner_are_news():
    assert [signature_for({"state": s}) for s in
            ("filing", "working", "checking", "building", "promoting", "abandoned")] == [None] * 6
    assert signature_for({"state": "ready"}) == "ready"
    assert signature_for({"state": "ready", "error": {"summary": "x"}}) == "ready!"
    for state in ("needs_input", "failed", "promoted", "rolled_back"):
        assert signature_for({"state": state}) == state


def test_a_device_is_stored_owner_only_and_listed_without_its_token(tmp_path):
    push = service(tmp_path)
    device = push.register("device-0001", {"provider": "fcm", "token": TOKEN, "app": "a.b", "name": "Fold8"})

    assert device["id"] == "device-0001" and "token" not in device
    info = push.info()
    assert info["providers"] == {"fcm": {"available": True, "project_id": "hermes-test"}}
    assert info["devices"] == [device] and TOKEN not in json.dumps(info)
    assert stat.S_IMODE(os.stat(push.registry.path).st_mode) == 0o600


def test_bad_devices_and_unconfigured_firebase_are_refused(tmp_path):
    push = service(tmp_path)
    for device_id, body in (("short", {"provider": "fcm", "token": TOKEN}),
                            ("device-0001", {"provider": "apns", "token": TOKEN}),
                            ("device-0001", {"provider": "fcm", "token": " "}),
                            ("device-0001", "nope")):
        with pytest.raises(BadDevice):
            push.register(device_id, body)
    with pytest.raises(Unavailable):
        push.register("device-0001", {"provider": "fcm", "token": TOKEN, "project_id": "another"})
    off = service(tmp_path, configured=False)
    assert off.info()["providers"]["fcm"] == {"available": False, "project_id": None}
    with pytest.raises(Unavailable):
        off.register("device-0001", {"provider": "fcm", "token": TOKEN})


def test_a_token_that_moves_to_a_new_id_replaces_the_old_row_and_delete_is_quiet(tmp_path):
    registry = Registry(tmp_path)
    registry.put("device-0001", "fcm", TOKEN)
    registry.put("device-0002", "fcm", TOKEN)
    assert [d["id"] for d in registry.devices()] == ["device-0002"]
    registry.delete("device-0002")
    registry.delete("device-0002")
    assert registry.devices() == []


def test_a_ready_run_sends_one_data_message_per_device_once(tmp_path):
    post = Post()
    push = service(tmp_path, post)
    push.register("device-0001", {"provider": "fcm", "token": TOKEN})

    wait(push.run_changed(run("ready")))
    assert push.run_changed(run("ready")) is None  # the same news twice
    assert push.run_changed(run("building", run_id="sb_2")) is None

    (url, kwargs), = post.calls
    assert url.endswith("/projects/hermes-test/messages:send")
    assert kwargs["headers"] == {"Authorization": "Bearer access"}
    assert kwargs["json"] == {"message": {
        "token": TOKEN, "android": {"priority": "HIGH"},
        "data": {"type": "selfbuild.run", "run_id": "sb_1", "state": "ready"}}}
    assert "notification" not in kwargs["json"]["message"]


def test_a_second_failed_promote_is_news_again(tmp_path):
    post = Post()
    push = service(tmp_path, post)
    push.register("device-0001", {"provider": "fcm", "token": TOKEN})

    wait(push.run_changed(run("ready")))
    push.run_changed(run("promoting"))
    wait(push.run_changed(run("ready", error={"summary": "merge failed"})))
    push.run_changed(run("promoting"))
    wait(push.run_changed(run("ready", error={"summary": "merge failed"})))

    assert len(post.calls) == 3


def test_an_unregistered_token_is_dropped_and_other_failures_keep_it(tmp_path):
    post = Post(Reply(500, "boom"), Reply(404, '{"error": {"status": "NOT_FOUND"}}'))
    push = service(tmp_path, post)
    push.register("device-0001", {"provider": "fcm", "token": TOKEN})

    wait(push.run_changed(run("failed")))
    assert len(push.registry.devices()) == 1
    wait(push.run_changed(run("ready")))
    assert push.registry.devices() == []


def test_send_never_raises_and_nothing_is_sent_with_no_devices_or_no_firebase(tmp_path):
    def explode(*_a, **_k):
        raise OSError("network down")

    fcm = Fcm(account(tmp_path), post=explode, token=lambda: "access")
    assert fcm.send(TOKEN, {"type": "x"}) == FAILED
    assert Fcm(account(tmp_path), post=Post(Reply(400, "UNREGISTERED")), token=lambda: "a").send(TOKEN, {}) == UNREGISTERED
    assert Fcm(account(tmp_path), post=Post(), token=lambda: "a").send(TOKEN, {}) == SENT
    invalid = Reply(400, '{"error": {"message": "The registration token is not a valid FCM registration token"}}')
    assert Fcm(account(tmp_path), post=Post(invalid), token=lambda: "a").send(TOKEN, {}) == UNREGISTERED

    assert service(tmp_path).run_changed(run("ready")) is None  # no devices
    off = service(tmp_path, configured=False)
    off.registry.put("device-0001", "fcm", TOKEN)
    assert off.run_changed(run("ready")) is None
    assert off.run_changed({"run": {}}) is None


def test_a_self_build_service_tells_push_about_its_runs(tmp_path, monkeypatch):
    from gateway.push import service as push_service
    from gateway.selfbuild import service as selfbuild_service

    seen = []
    monkeypatch.setattr(push_service.PushService, "run_changed", lambda self, event: seen.append(event))
    monkeypatch.setattr(selfbuild_service, "_services", {})
    built = selfbuild_service.get_service(tmp_path)
    for listener in list(built._listeners):
        listener({"run": {"id": "sb_9", "state": "ready"}})
    assert seen == [{"run": {"id": "sb_9", "state": "ready"}}]
