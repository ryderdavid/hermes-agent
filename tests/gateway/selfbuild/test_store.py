"""The durable store: runs, channels, events and the files they live in."""

import json

import pytest

from gateway.selfbuild.store import Store, UnknownRun, empty_channels, public_run


def _build(build_id, channel="dev"):
    return {"id": build_id, "target": "app", "channel": channel, "version": "1", "tag": f"dev/{build_id}",
            "commit": "c" * 40, "notes": "", "created_at": 1.0, "apk": None, "gateway": None}


def test_runs_survive_a_new_store_object_and_hide_private_fields(tmp_path):
    store = Store(tmp_path / "sb")
    run = store.create_run({"request": "@Hermes x", "_owner": {"pid": 1}})
    store.update_run(run["id"], state="working", phase_text="Working", _worktree="/w")
    again = Store(tmp_path / "sb").get_run(run["id"])
    assert again["state"] == "working" and again["_worktree"] == "/w"
    assert again["updated_at"] > again["created_at"] and run["id"].startswith("sb_")
    public = public_run(again)
    assert not [key for key in public if key.startswith("_")]
    assert set(public) == {"id", "created_at", "updated_at", "state", "target", "kind", "title", "request",
                           "bead_id", "origin", "phase_text", "attempt", "build", "error", "question", "actions"}


def test_unknown_and_hostile_ids_are_unknown_runs(tmp_path):
    store = Store(tmp_path / "sb")
    for bad in ("sb_missing", "../channels", "sb_../../x", "", None, 7):
        with pytest.raises(UnknownRun):
            store.get_run(bad)
    assert store.apk_path("../runs") is None and store.get_build("../../etc") is None


def test_runs_list_newest_first_and_every_change_is_one_event(tmp_path):
    store = Store(tmp_path / "sb")
    first = store.create_run({"created_at": 10.0})
    second = store.create_run({"created_at": 20.0})
    store.update_run(first["id"], state="working")
    assert [run["id"] for run in store.list_runs()] == [second["id"], first["id"]]
    events = store.events_after(0)
    assert [e["seq"] for e in events] == [1, 2, 3]
    assert [e["run_id"] for e in events] == [first["id"], second["id"], first["id"]]
    assert store.last_seq() == 3 and store.events_after(2)[0]["run_id"] == first["id"]


def test_publish_keeps_the_last_working_build_as_previous_and_swap_returns_to_it(tmp_path):
    store = Store(tmp_path / "sb")
    assert store.channels() == empty_channels() and store.channels_bytes() == b""
    with pytest.raises(LookupError):
        store.swap_channel("app", "dev")
    store.publish_build(_build("app-dev-0001"))
    store.publish_build(_build("app-dev-0002"))
    channels = store.publish_build(_build("app-dev-0003"))
    assert channels["app"]["dev"]["current"]["id"] == "app-dev-0003"
    assert channels["app"]["dev"]["previous"]["id"] == "app-dev-0002"
    assert channels["app"]["stable"] == {"current": None, "previous": None}
    swapped = store.swap_channel("app", "dev")["app"]["dev"]
    assert (swapped["current"]["id"], swapped["previous"]["id"]) == ("app-dev-0002", "app-dev-0003")
    assert store.get_build("app-dev-0001")["tag"] == "dev/app-dev-0001"
    assert json.loads(store.channels_bytes())["app"]["dev"]["current"]["id"] == "app-dev-0002"


def test_documents_are_claimed_once_and_counters_count(tmp_path):
    store = Store(tmp_path / "sb")
    store.put_doc("pending", "sb_1", {"run_id": "sb_1"})
    assert [key for key, _ in store.docs("pending")] == ["sb_1"]
    assert store.take_doc("pending", "sb_1") == {"run_id": "sb_1"}
    assert store.take_doc("pending", "sb_1") is None and store.docs("pending") == []
    assert [store.next_counter("app-dev") for _ in range(3)] == [1, 2, 3]
    assert Store(tmp_path / "sb").next_counter("app-dev") == 4


def test_log_tail_returns_the_last_lines(tmp_path):
    store = Store(tmp_path / "sb")
    run = store.create_run({})
    for n in range(10):
        store.log(run["id"], f"line {n}")
    tail = store.log_tail(run["id"], 3).splitlines()
    assert len(tail) == 3 and tail[-1].endswith("line 9")
    with pytest.raises(UnknownRun):
        store.log_tail("sb_nope")
