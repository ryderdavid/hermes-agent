"""design_artifact_export: identity, standalone/size checks, write-once store, D10 base rules, isolation.

openspec contextual-visual-replies tasks 3.3 / 3.4 (gateway half). Open Design is faked at the daemon
boundary (``OpenDesignClient``); the live round trip is ``scripts/design_artifact_live_demo.py``.
"""

from __future__ import annotations

import json
import os
import threading

import pytest

from tools import design_artifact_export as tool
from tools.design_artifact_od import OdExport, OdVersion, OpenDesignClient
from tools.design_artifact_store import (
    MAX_BYTES, ArtifactStore, ExportRejected, check_standalone, inject_meta, validate_title,
)

PAGE = ("<!doctype html><html><head><meta charset=\"utf-8\"><title>Brief</title>"
        "<style>h1{color:#123;background:url(data:image/png;base64,AAAA)}</style></head>"
        "<body><h1>{headline}</h1><p>Body stays.</p><a href=\"#s\">s</a>"
        "<svg xmlns=\"http://www.w3.org/2000/svg\"><use href=\"#d\"/></svg></body></html>")


def page(headline="Q3 is at risk"):
    return PAGE.replace("{headline}", headline)


class FakeOD:
    """An Open Design entry file with linear versions, like the real daemon."""

    def __init__(self, html=None, allowed=()):
        self.vers: list[OdVersion] = []
        self.content: dict[str, str] = {}
        self.exports = 0
        self.mutate_during_export = False
        self.allowed = allowed
        self.write(html or page())

    def write(self, html, source="manual"):
        self.html = html
        for v in self.vers:
            v.current = False
        version = OdVersion(f"v-{len(self.vers) + 1:04d}", len(self.vers) + 1, True, source, "")
        self.vers.append(version)
        self.content[version.id] = html
        return version.id

    @property
    def current(self):
        return next(v for v in self.vers if v.current).id

    # -- the OpenDesignClient surface the tool uses --
    def check_scope(self, project_id):
        OpenDesignClient(allowed_projects=self.allowed).check_scope(project_id)

    def versions(self, project_id, entry):
        return [OdVersion(v.id, v.version, v.current, v.source, "") for v in self.vers]

    def export_html(self, project_id, entry, title):
        self.exports += 1
        if self.mutate_during_export:
            self.write(self.html + "<!-- concurrent edit -->")
            return OdExport(self.content[self.vers[-2].id], 0)
        return OdExport(self.html, 0)

    def restore(self, project_id, entry, version_id):
        new_id = self.write(self.content[version_id], source="restore")
        return OdVersion(new_id, len(self.vers), True, "restore", "")


@pytest.fixture
def env(tmp_path):
    od = FakeOD()
    root = tmp_path / "home" / "artifacts" / "design"

    def run(action="export", owner="chat-a", **args):
        args = {"project_id": "hermes-gen60-demo", "artifact_id": "slip-brief", **args}
        fn = {"export": tool.export_revision, "restore": tool.restore_base, "history": tool.history}[action]
        if action == "history":
            return fn(args, owner=owner, root=root)
        return fn(args, client=od, owner=owner, root=root)

    return od, root, run


def first(run, od, **extra):
    return run(slug="q3-briefing", title="Q3 briefing", revision_id=od.current, **extra)


def files(root):
    return sorted(p.name for p in root.rglob("*") if p.is_file() and not p.name.startswith("."))


# --- happy path, identity and meta ---------------------------------------------------------------------

def test_first_export_writes_r1_with_both_meta_tags_and_a_manifest_entry(env):
    od, root, run = env
    out = first(run, od)
    assert out["n"] == 1 and out["head"] and out["media"] == f"MEDIA:{out['path']}"
    assert out["path"].endswith("artifacts/design/hermes-gen60-demo/slip-brief/q3-briefing.r1.html")
    data = open(out["path"], "rb").read()
    head = data[:65536].decode()
    assert head.count('name="hermes-artifact"') == 1
    assert (f'content="project=hermes-gen60-demo;artifact=slip-brief;revision={od.current};n=1;'
            'title=Q3 briefing"') in head
    assert '<meta name="hermes-color-scheme" content="adaptive">' in head
    assert out["sha256"] == __import__("hashlib").sha256(data).hexdigest()
    manifest = json.loads((root / "hermes-gen60-demo/slip-brief/manifest.json").read_text())
    assert [r["n"] for r in manifest["revisions"]] == [1]
    assert manifest["revisions"][0]["authoring"] == "hermes-authored-project-file"
    assert manifest["owner"] == "chat-a" and manifest["open_design"] == {"project": "hermes-gen60-demo",
                                                                         "entry": "index.html"}
    assert not os.access(out["path"], os.W_OK)  # read-only on disk


def test_revision_two_changes_only_the_headline_and_r1_is_untouched(env):
    od, _root, run = env
    r1 = first(run, od)
    r1_bytes = open(r1["path"], "rb").read()
    rid = od.write(page("Q3 needs attention"))
    r2 = run(revision_id=rid, base_n=1)
    assert r2["n"] == 2 and r2["parent_n"] is None
    assert open(r1["path"], "rb").read() == r1_bytes
    a, b = r1_bytes.decode(), open(r2["path"], "rb").read().decode()
    assert "Q3 is at risk" in a and "Q3 needs attention" in b
    assert a.replace("Q3 is at risk", "X").replace(r1["revision_id"], "R").replace("n=1", "n=N") == \
        b.replace("Q3 needs attention", "X").replace(r2["revision_id"], "R").replace("n=2", "n=N")


def test_existing_identity_meta_in_the_export_is_replaced_not_duplicated():
    doc = ('<html><head><meta name="hermes-artifact" content="project=evil;artifact=x;revision=y;n=9">'
           '<meta name=hermes-color-scheme content="light"></head><body></body></html>')
    out = inject_meta(doc, "project=p;artifact=a;revision=r;n=1;title=t")
    assert out.count("hermes-artifact") == 1 and "evil" not in out and out.count("hermes-color-scheme") == 1


@pytest.mark.parametrize("bad", [
    {"project_id": "../etc"}, {"project_id": "a" * 65}, {"artifact_id": "a/b"}, {"artifact_id": ""},
    {"slug": "Q3 Brief"}, {"slug": "x" * 49}, {"title": "a" * 121}, {"title": "<b>x</b>"},
    {"title": "ok; n=7"}, {"entry": "../secret.html"}, {"entry": "/abs.html"}, {"entry": "x.js"},
    {"revision_id": "v 1"},
])
def test_bad_ids_slugs_titles_and_entries_write_nothing(env, bad):
    od, root, run = env
    args = {"slug": "q3-briefing", "title": "Q3 briefing", "revision_id": od.current, **bad}
    with pytest.raises(ExportRejected):
        run(**args)
    assert files(root) == [] and od.exports == 0


def test_title_entities_count_toward_the_limit():
    validate_title("A & B")
    with pytest.raises(ExportRejected):
        validate_title("&" * 30)  # 150 characters once escaped


# --- standalone and size checks ------------------------------------------------------------------------

@pytest.mark.parametrize("snippet,kind", [
    ('<script src="https://cdn.example.com/x.js"></script>', "external_reference"),
    ('<link rel="stylesheet" href="https://fonts.googleapis.com/css?family=Inter">', "external_reference"),
    ('<link rel="preload" href="font.woff2">', "link_element"),
    ('<img src="//cdn.example.com/a.png">', "external_reference"),
    ('<img srcset="data:image/png;base64,AA 1x, http://x.test/b.png 2x">', "external_reference"),
    ('<video poster="https://x.test/p.jpg"></video>', "external_reference"),
    ('<style>@import "theme.css";</style>', "css_import"),
    ('<style>@import url(https://x.test/a.css);</style>', "css_import"),
    ('<style>body{background:url(https://x.test/bg.png)}</style>', "external_reference"),
    ('<div style="background:url(\'bg.png\')"></div>', "unresolved_asset"),
    ('<base href="https://x.test/">', "base_element"),
    ('<iframe src="https://x.test/"></iframe>', "external_reference"),
    ('<a href="https://example.com">out</a>', "external_reference"),
    ('<img src="logo.png">', "unresolved_asset"),
    ('<img src="file:///etc/passwd">', "forbidden_scheme"),
    ('<meta http-equiv="refresh" content="0;url=https://x.test">', "meta_refresh"),
    ('<img src=" HTTPS://x.test/a.png">', "external_reference"),
])
def test_standalone_check_rejects_outside_references(env, snippet, kind):
    assert kind in {p["kind"] for p in check_standalone(page().replace("</body>", snippet + "</body>")).problems}
    od, root, run = env
    od.write(page().replace("</body>", snippet + "</body>"))
    with pytest.raises(ExportRejected) as exc:
        first(run, od)
    assert exc.value.code == "not_standalone" and files(root) == []


def test_self_contained_page_with_anchors_data_urls_and_inline_svg_passes():
    assert check_standalone(page()).ok
    assert check_standalone('<a href="mailto:a@b.c">m</a><!-- <img src="https://x"> -->').ok


def test_oversized_export_after_injection_is_rejected_and_leaves_nothing(env):
    od, root, run = env
    filler = "x" * (MAX_BYTES - len(page()) - 10)  # fits before injection, not after
    od.write(page().replace("Body stays.", filler))
    with pytest.raises(ExportRejected) as exc:
        first(run, od)
    assert exc.value.code == "too_large" and files(root) == []


# --- write-once, numbering and restart -----------------------------------------------------------------

def test_numbering_survives_a_restart_and_skips_orphans(env, tmp_path):
    od, root, run = env
    first(run, od)
    # a crashed write left an orphan r2 file with no manifest entry: never reused, never overwritten
    orphan = root / "hermes-gen60-demo/slip-brief/q3-briefing.r2.html"
    orphan.write_text("orphan")
    rid = od.write(page("Softer"))
    out = run(revision_id=rid, base_n=1)  # fresh call = fresh process state; only the manifest is read
    assert out["n"] == 3 and orphan.read_text() == "orphan"


def test_refuses_to_overwrite_an_existing_revision_path(env):
    od, root, run = env
    first(run, od)
    store = ArtifactStore(root, "hermes-gen60-demo", "slip-brief")
    manifest = store.read_manifest()
    from tools.design_artifact_store import Revision
    rev = Revision(1, "v-x", None, "0", 1, "now", "q3-briefing.r1.html", "t")
    with store.locked(), pytest.raises(ExportRejected) as exc:
        store.write_revision(manifest, rev, b"new")
    assert exc.value.code == "revision_exists"


def test_a_failed_manifest_write_removes_the_new_file(env, monkeypatch):
    od, root, run = env
    first(run, od)
    od.write(page("Two"))
    monkeypatch.setattr(ArtifactStore, "_replace_manifest", lambda self, m: (_ for _ in ()).throw(OSError("disk")))
    with pytest.raises(OSError):
        run(revision_id=od.current, base_n=1)
    assert files(root) == ["manifest.json", "q3-briefing.r1.html"]


def test_concurrent_exports_get_distinct_numbers(env):
    od, _root, run = env
    first(run, od)
    od.write(page("Two"))
    results, errors = [], []

    def go():
        try:
            results.append(run(base_n=1)["n"])
        except ExportRejected as exc:
            errors.append(exc.code)

    threads = [threading.Thread(target=go) for _ in range(2)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    # one wins; the other sees r2 is now head (or that nothing changed) and is refused, never a clash
    assert results == [2] and errors and set(errors) <= {"not_head", "no_change"}


# --- conflicts and the D10 base rules ------------------------------------------------------------------

def test_stale_revision_id_and_concurrent_edit_are_refused(env):
    od, root, run = env
    stale = od.current
    od.write(page("edited elsewhere"))
    with pytest.raises(ExportRejected) as exc:
        run(slug="q3-briefing", title="T", revision_id=stale)
    assert exc.value.code == "revision_not_current"
    od.mutate_during_export = True
    with pytest.raises(ExportRejected) as exc:
        run(slug="q3-briefing", title="T", revision_id=od.current)
    assert exc.value.code == "open_design_changed" and files(root) == []


def test_unchanged_file_is_not_a_new_revision(env):
    od, _root, run = env
    first(run, od)
    with pytest.raises(ExportRejected) as exc:
        run(base_n=1)
    assert exc.value.code == "no_change"


def test_base_is_required_after_r1_and_must_exist(env):
    od, _root, run = env
    first(run, od)
    od.write(page("x"))
    with pytest.raises(ExportRejected) as exc:
        run()
    assert exc.value.code == "base_required"
    with pytest.raises(ExportRejected) as exc:
        run(base_n=7)
    assert exc.value.code == "no_such_revision"


def test_non_head_base_is_refused_until_the_owner_chooses_then_r3_records_parent_1(env):
    od, _root, run = env
    first(run, od)
    od.write(page("Second take"))
    run(base_n=1)
    od.write(page("Viewer edits r1"))
    with pytest.raises(ExportRejected) as exc:  # viewing r1 while r2 exists: ask first (D10)
        run(base_n=1)
    assert exc.value.code == "not_head" and exc.value.details["head_n"] == 2
    # owner: "start from r1" -> restore r1, edit, export with parent_n=1
    restored = run("restore", base_n=1)
    assert restored["restored_from_n"] == 1 and od.html == page()
    od.write(page("Softer, from r1"))
    r3 = run(base_n=1, parent_n=1)
    assert r3["n"] == 3 and r3["parent_n"] == 1 and "not included" in r3["note"]
    assert ";parent=1;" in open(r3["path"]).read()
    hist = run("history")
    assert [(r["n"], r["head"], r["parent_n"]) for r in hist["revisions"]] == [(1, False, None), (2, False, None),
                                                                               (3, True, 1)]


def test_apply_to_latest_is_an_ordinary_revision_with_no_parent(env):
    od, _root, run = env
    first(run, od)
    od.write(page("Two"))
    run(base_n=1)
    od.write(page("Three"))
    out = run(base_n=2, parent_n=2)  # parent equal to head collapses to an ordinary revision
    assert out["n"] == 3 and out["parent_n"] is None and ";parent=" not in open(out["path"]).read()


# --- scope and session isolation -----------------------------------------------------------------------

def test_another_chat_cannot_revise_restore_or_read_the_artifact(env):
    od, _root, run = env
    first(run, od)
    od.write(page("hijack"))
    for action, extra in (("export", {"base_n": 1}), ("restore", {"base_n": 1}), ("history", {})):
        with pytest.raises(ExportRejected) as exc:
            run(action, owner="chat-b", **extra)
        assert exc.value.code == "foreign_session"
    # the same artifact id in another chat's own project namespace is a separate artifact
    other = run(owner="chat-b", project_id="hermes-gen60-other", slug="b", title="B", revision_id=od.current)
    assert other["n"] == 1 and "hermes-gen60-other" in other["path"]


def test_entry_and_slug_are_bound_by_the_first_export(env):
    od, _root, run = env
    first(run, od)
    od.write(page("x"))
    with pytest.raises(ExportRejected) as exc:
        run(base_n=1, entry="other.html")
    assert exc.value.code == "scope_conflict"
    with pytest.raises(ExportRejected) as exc:
        run(base_n=1, slug="renamed")
    assert exc.value.code == "scope_conflict"


def test_allowed_projects_scope(env):
    od, _root, run = env
    od.allowed = ("hermes-gen60-*",)
    first(run, od)
    with pytest.raises(ExportRejected) as exc:
        run(project_id="someone-elses", slug="x", title="X", revision_id=od.current)
    assert exc.value.code == "project_out_of_scope"


# --- tool surface --------------------------------------------------------------------------------------

def test_tool_reports_rejections_as_text_and_announces_nothing(monkeypatch, tmp_path):
    od = FakeOD(html=page().replace("</head>", '<link rel="stylesheet" href="https://cdn.x/a.css"></head>'))
    monkeypatch.setattr(tool, "_client", lambda: od)
    monkeypatch.setattr(tool, "_owner", lambda: "chat-a")
    monkeypatch.setattr(tool, "design_root", lambda: tmp_path / "artifacts" / "design")
    out = json.loads(tool.design_artifact_export_tool({"project_id": "p", "artifact_id": "a", "slug": "s",
                                                       "title": "T"}))
    assert out["reason"] == "not_standalone" and "do not announce a revision" in out["error"]
    assert "MEDIA:" not in json.dumps(out) and not (tmp_path / "artifacts" / "design" / "p" / "a" / "s.r1.html").exists()


def test_tool_is_hidden_until_opted_in(monkeypatch):
    from tools import design_artifact_od
    monkeypatch.setattr(design_artifact_od, "design_config", dict)
    assert tool.check_design_artifacts_enabled() is False
    monkeypatch.setattr(design_artifact_od, "design_config", lambda: {"enabled": True})
    assert tool.check_design_artifacts_enabled() is True


def test_storage_is_under_home_and_outside_pruned_dirs(monkeypatch, tmp_path):
    from tools.design_artifact_store import design_root
    root = design_root(tmp_path)
    assert root == tmp_path / "artifacts" / "design"
    assert not any(part in {"cache", "scratch", "audio_cache", "images", "screenshots"} for part in root.parts[-2:])
