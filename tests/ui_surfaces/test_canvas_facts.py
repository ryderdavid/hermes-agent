"""Facts for live cards (docs/ui-surfaces.md, part "Canvas"): a reading has a time and is fresh; what
cannot be read is stale with its last good reading, or unknown; reading never raises. The file and Beads
readers are here; the thread and session readers are tested with the gateway (tests/tui_gateway)."""

import json
import re
import subprocess
from types import SimpleNamespace

import pytest

from ui_surfaces import canvas_facts
from ui_surfaces.canvas_facts import FactBook, changed, read_artifact, read_bead, reading, resolve

STAMP = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ")


def card(element_id, kind, ref):
    return {"id": element_id, "kind": "card", "label": "", "x": 0, "y": 0, "w": 1, "h": 1, "ref": {"kind": kind, "id": ref}}


def doc(*elements):
    return {"schema": 1, "elements": list(elements)}


def test_a_reading_is_stamped_and_a_failed_one_is_stale_with_the_last_good_reading():
    book, answers = FactBook(), [reading("running", title="Fix it", detail="tests", progress=0.6), None]
    document = doc(card("c1", "thread", "sa-1"), {"id": "n", "kind": "node", "label": "", "x": 0, "y": 0, "w": 1, "h": 1})

    first = resolve(document, {"thread": lambda _ref: answers[0]}, book, "chat")
    second = resolve(document, {"thread": lambda _ref: answers[1]}, book, "chat")

    assert list(first) == ["c1"]  # only cards have facts
    assert first["c1"] == {"title": "Fix it", "status": "running", "detail": "tests", "progress": 0.6,
                           "read_at": first["c1"]["read_at"], "stale": False}
    assert STAMP.fullmatch(first["c1"]["read_at"])
    assert second["c1"] == {**first["c1"], "stale": True}  # the time of the last good reading


def test_what_was_never_read_is_unknown_and_a_reader_that_raises_is_not_an_error():
    def boom(_ref):
        raise RuntimeError("the thing is gone")

    facts = resolve(doc(card("c1", "thread", "x"), card("c2", "martian", "y"), card("c3", "bead", "z")),
                    {"thread": boom, "bead": lambda _ref: None}, FactBook(), "chat")

    assert facts == {key: {"stale": True, "status": "unknown"} for key in ("c1", "c2", "c3")}


def test_last_good_readings_are_kept_per_conversation_and_one_ref_is_read_once():
    book, calls = FactBook(), []

    def reader(ref):
        calls.append(ref)
        return reading("open", title=ref)

    resolve(doc(card("c1", "session", "s"), card("c2", "session", "s")), {"session": reader}, book, "chat")

    assert calls == ["s"]
    assert resolve(doc(card("c1", "session", "s")), {}, book, "other")["c1"] == {"stale": True, "status": "unknown"}
    assert resolve(doc(card("c1", "session", "s")), {}, book, "chat")["c1"]["stale"] is True


def test_a_reading_keeps_only_known_statuses_and_a_progress_between_0_and_1():
    assert reading("exploding", progress=3, title="  a\n b ", detail="") == {"title": "a b", "status": "unknown"}
    assert reading("done", progress=1)["progress"] == 1 and "progress" not in reading("done", progress=True)
    assert len(reading("open", detail="x" * 900)["detail"]) == 300


def test_changed_ignores_the_time_of_reading():
    old = {"a": {"status": "running", "read_at": "1", "stale": False}, "b": {"status": "open", "read_at": "1", "stale": False}}
    new = {"a": {"status": "running", "read_at": "2", "stale": False}, "b": {"status": "closed", "read_at": "2", "stale": False},
           "c": {"stale": True, "status": "unknown"}}

    assert changed(old, new) == {"b": new["b"], "c": new["c"]}
    assert changed(new, new) == {}


def test_an_artifact_is_a_file_under_the_allowed_roots(tmp_path, monkeypatch):
    home, work = tmp_path / "home", tmp_path / "work"
    (home / "cache").mkdir(parents=True)
    work.mkdir()
    monkeypatch.setenv("HERMES_HOME", str(home))
    monkeypatch.setenv("TERMINAL_ENV", "local")
    report = work / "report.md"
    report.write_text("x" * 2048)
    outside = tmp_path / "outside.txt"
    outside.write_text("no")

    fact = read_artifact("report.md", str(work))

    assert fact["title"] == "report.md" and fact["status"] == "open"
    assert re.fullmatch(r"2\.0 kB, modified \d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", fact["detail"])
    assert read_artifact(str(work), str(work))["detail"].startswith("folder, modified ")
    for unreadable in ("missing.md", str(outside), "../outside.txt", ".env"):
        assert read_artifact(unreadable, str(work)) is None
    report.unlink()  # a vanished file: the card goes stale and keeps the time it was last seen
    book, document = FactBook(), doc(card("c", "artifact", "report.md"))
    report.write_text("back")
    seen = resolve(document, {"artifact": lambda ref: read_artifact(ref, str(work))}, book, "chat")["c"]
    report.unlink()
    gone = resolve(document, {"artifact": lambda ref: read_artifact(ref, str(work))}, book, "chat")["c"]
    assert seen["stale"] is False and gone == {**seen, "stale": True}


def bd(stdout="", returncode=0, error=None):
    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        if error is not None:
            raise error
        return SimpleNamespace(stdout=stdout, returncode=returncode)
    return run, calls


@pytest.mark.parametrize("status, expect", [("open", "open"), ("in_progress", "running"), ("blocked", "waiting"),
                                            ("deferred", "waiting"), ("closed", "closed"), ("tombstone", "unknown")])
def test_a_bead_is_read_with_bd_show_and_its_status_mapped(status, expect, tmp_path):
    run, calls = bd(json.dumps([{"id": "proj-a1", "title": "Ship the canvas", "status": status,
                                 "issue_type": "task", "priority": 2}]))

    fact = read_bead("proj-a1", str(tmp_path), FactBook(), run=run, command=lambda: "/opt/bin/bd")

    assert fact == {"title": "Ship the canvas", "status": expect, "detail": f"{status}, task, P2"}
    (argv, kwargs), = calls
    assert argv == ["/opt/bin/bd", "show", "--id=proj-a1", "--json"]
    assert kwargs["cwd"] == str(tmp_path) and kwargs["timeout"] == canvas_facts.BEAD_TIMEOUT_SECONDS <= 5
    assert kwargs["stdin"] == subprocess.DEVNULL


def test_a_missing_failing_or_slow_bd_never_raises_and_gives_no_reading(tmp_path):
    cwd = str(tmp_path)
    assert read_bead("proj-a1", cwd, FactBook(), run=bd()[0], command=lambda: None) is None  # bd not installed
    for run in (bd("", returncode=1)[0], bd("not json")[0], bd("[]")[0], bd('{"title": "no status"}')[0],
                bd(error=subprocess.TimeoutExpired("bd", 3))[0], bd(error=OSError("exec failed"))[0]):
        assert read_bead("proj-a1", cwd, FactBook(), run=run, command=lambda: "bd") is None
    run, calls = bd("[]")
    for bad_id in ("--help", "", "a b", "x" * 200, None):
        assert read_bead(bad_id, cwd, FactBook(), run=run, command=lambda: "bd") is None
    assert calls == []  # an id that could be read as an option never reaches the command line
    facts = resolve(doc(card("c", "bead", "proj-a1")),
                    {"bead": lambda ref: read_bead(ref, cwd, FactBook(), run=bd()[0], command=lambda: None)},
                    FactBook(), "chat")
    assert facts["c"] == {"stale": True, "status": "unknown"}


def test_one_bd_answer_serves_the_reads_that_follow_at_once(tmp_path):
    run, calls = bd(json.dumps({"title": "T", "status": "open"}))
    book = FactBook()

    first = read_bead("proj-a1", str(tmp_path), book, run=run, command=lambda: "bd")
    second = read_bead("proj-a1", str(tmp_path), book, run=run, command=lambda: "bd")

    assert first == second == {"title": "T", "status": "open", "detail": "open"} and len(calls) == 1
