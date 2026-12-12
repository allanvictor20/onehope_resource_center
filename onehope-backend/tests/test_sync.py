"""
Tests for the Drive → store sync, using an in-memory fake of the Drive API.
Set TEST_DATABASE_URL=postgresql://... to also run the store tests on Postgres.
"""

import re
from datetime import datetime, timedelta, timezone

import pytest

from app.db.store import INDEXED, MEDIA, UNSUPPORTED, TOO_LARGE, EMPTY, ERROR
from app.drive import sync as drive_sync
from tests.conftest import BACKENDS, make_services, make_settings

FOLDER = drive_sync.FOLDER_MIME
SHORTCUT = drive_sync.SHORTCUT_MIME
PDF = "application/pdf"


# ── FAKE DRIVE ────────────────────────────────────────────────────────────────

class _Call:
    def __init__(self, fn):
        self.execute = fn


class FakeDrive:
    """Just enough of service.files().list/get for the sync code."""

    PAGE_SIZE = 2   # small, so pagination is exercised

    def __init__(self):
        self.items = {}
        self.text = {}
        self.extract_calls = []

    def add(self, id, name, mime=PDF, parent="root", modified="2026-01-01T00:00:00Z",
            size=1000, text=None, target=None, target_mime=None):
        item = {"id": id, "name": name, "mimeType": mime, "parents": [parent],
                "modifiedTime": modified, "webViewLink": f"https://drive.google.com/file/d/{id}/view"}
        if size is not None and mime != FOLDER:
            item["size"] = str(size)
        if target:
            item["shortcutDetails"] = {"targetId": target, "targetMimeType": target_mime}
        self.items[id] = item
        if text is not None:
            self.text[id] = text
        return item

    def files(self):
        return self

    def list(self, q, pageToken=None, **kwargs):
        parent = re.match(r"'([^']+)' in parents", q).group(1)
        children = sorted((i for i in self.items.values() if parent in i["parents"]), key=lambda i: i["id"])
        start = int(pageToken or 0)
        page = children[start:start + self.PAGE_SIZE]
        resp = {"files": [dict(i) for i in page]}
        if start + self.PAGE_SIZE < len(children):
            resp["nextPageToken"] = str(start + self.PAGE_SIZE)
        return _Call(lambda: resp)

    def get(self, fileId, **kwargs):
        def run():
            if fileId not in self.items:
                raise RuntimeError("not found")
            return dict(self.items[fileId])
        return _Call(run)

    def extract(self, file_id, mime_type, name, service):
        self.extract_calls.append(file_id)
        text = self.text.get(file_id)
        if isinstance(text, Exception):
            raise text
        return text or ""


def as_sections(extract):
    """Wraps a text-returning fake extractor in the sections format."""
    return lambda *a: [(None, extract(*a))]


@pytest.fixture
def drive(monkeypatch):
    fake = FakeDrive()
    monkeypatch.setattr(drive_sync, "extract_sections", as_sections(fake.extract))
    return fake


@pytest.fixture
def store(make_store):
    return make_store("sqlite", "sync.db")


FOLDER_SETTINGS = make_settings(drive_folder_id="root")


@pytest.fixture
def drive_service(drive, monkeypatch):
    """Makes sync_from_env (and the worker) use the fake Drive."""
    monkeypatch.setattr(drive_sync, "get_drive_service", lambda *a: drive)
    return drive


def sync(store, drive, **kwargs):
    return drive_sync.run_sync(store, drive, lambda: drive_sync.list_folder_files(drive, "root"), **kwargs)


LONG = "This is a sample OneHope training document with plenty of readable text in it. " * 3


# ── LISTING ───────────────────────────────────────────────────────────────────

def test_lists_nested_folders_with_paths_pagination_and_shortcuts(drive):
    drive.add("fold-a", "Training", FOLDER, size=None)
    drive.add("fold-b", "Spark", FOLDER, parent="fold-a", size=None)
    drive.add("d1", "Root doc.pdf")
    drive.add("d2", "Training doc.pdf", parent="fold-a")
    drive.add("d3", "Spark doc.pdf", parent="fold-b")
    drive.add("d4", "Another root.pdf")
    drive.add("d5", "Third root.pdf")
    # A shortcut in the root pointing at a file kept elsewhere.
    drive.add("elsewhere", "Shared manual.pdf", parent="other-place")
    drive.add("sc1", "Shared manual (shortcut)", SHORTCUT, size=None, target="elsewhere", target_mime=PDF)
    # A shortcut loop back to the root must not recurse forever.
    drive.add("sc2", "Loop", SHORTCUT, parent="fold-b", size=None, target="root", target_mime=FOLDER)

    files = {f["file_id"]: f for f in drive_sync.list_folder_files(drive, "root")}
    assert set(files) == {"d1", "d2", "d3", "d4", "d5", "elsewhere"}
    assert files["d1"]["folder"] == "General"
    assert files["d2"]["folder"] == "Training"
    assert files["d3"]["folder"] == "Training / Spark"
    assert files["elsewhere"]["name"] == "Shared manual.pdf"
    assert files["d1"]["drive_url"].endswith("/d1/view")


# ── SYNC BEHAVIOUR ────────────────────────────────────────────────────────────

def test_first_sync_reads_everything_and_classifies(store, drive, monkeypatch):
    monkeypatch.setattr(drive_sync, "MAX_FILE_MB", 1)
    drive.add("doc", "Manual.pdf", text=LONG)
    drive.add("vid", "Film.mp4", "video/mp4")
    drive.add("img", "Poster.png", "image/png")
    drive.add("zip", "Archive.zip", "application/zip")
    drive.add("big", "Huge.pdf", size=5 * 1024 * 1024, text=LONG)
    drive.add("scan", "Scanned.pdf", text="   ")
    drive.add("bad", "Broken.pdf", text=ValueError("corrupt PDF"))

    result = sync(store, drive)
    statuses = {fid: d["status"] for fid, d in store.snapshot().items()}
    assert statuses == {"doc": INDEXED, "vid": MEDIA, "img": MEDIA, "zip": UNSUPPORTED,
                        "big": TOO_LARGE, "scan": EMPTY, "bad": ERROR}
    assert (result.added, result.failed, result.total_files) == (6, 1, 7)
    # Media, unsupported and oversized files are never downloaded.
    assert set(drive.extract_calls) == {"doc", "scan", "bad"}


def test_second_sync_only_touches_changes(store, drive):
    drive.add("a", "A.pdf", text=LONG)
    drive.add("b", "B.pdf", text=LONG)
    drive.add("c", "C.pdf", text=LONG)
    sync(store, drive)
    drive.extract_calls.clear()

    drive.add("new", "New upload.pdf", text=LONG)                                 # added
    drive.add("a", "A.pdf", modified="2026-02-01T00:00:00Z", text=LONG + " v2")  # edited
    drive.items["b"]["name"] = "B renamed.pdf"                                    # renamed only
    del drive.items["c"]                                                         # deleted

    result = sync(store, drive)
    assert drive.extract_calls == ["new", "a"]          # new files first, rename not re-read
    assert (result.added, result.updated, result.renamed, result.removed, result.unchanged) == (1, 1, 1, 1, 0)
    assert result.added_names == ["New upload.pdf"]
    snap = store.snapshot()
    assert set(snap) == {"a", "b", "new"}
    assert snap["b"]["name"] == "B renamed.pdf"
    assert "v2" in next(d["text"] for d in store.all_documents() if d["file_id"] == "a")

    drive.extract_calls.clear()
    result = sync(store, drive)
    assert drive.extract_calls == [] and result.unchanged == 3 and not result.changed


def test_quiet_sync_never_touches_the_database(store, drive_service):
    """Lets a free Neon/Supabase database sleep between real changes."""
    from sqlalchemy import event
    drive = drive_service
    drive.add("a", "A.pdf", text=LONG)
    drive_sync.sync_from_env(store, settings=FOLDER_SETTINGS)

    queries = []
    event.listen(store.engine, "before_cursor_execute", lambda *a, **k: queries.append(a[2]))
    for _ in range(3):
        drive_sync.sync_from_env(store, settings=FOLDER_SETTINGS)
    assert queries == []

    drive.add("b", "B.pdf", text=LONG)                   # a real change does write
    drive_sync.sync_from_env(store, settings=FOLDER_SETTINGS)
    assert queries


def test_file_that_crashed_the_server_is_skipped_after_restart(store, drive, monkeypatch):
    """Simulates the server dying (out of memory) while reading a file."""
    drive.add("ok", "Fine.pdf", text=LONG)
    drive.add("huge", "Huge deck.pptx", text=LONG)
    sync(store, drive)
    drive.add("huge", "Huge deck.pptx", modified="2026-03-01T00:00:00Z", text=LONG)

    def die_on_huge(file_id, *a):
        if file_id == "huge":
            raise SystemExit("killed")          # like the OS killing the process
        return LONG
    monkeypatch.setattr(drive_sync, "extract_sections", as_sections(die_on_huge))
    monkeypatch.setattr(drive_sync, "_crash_checked", False)
    marker_written = []
    real_set = store.set_state
    monkeypatch.setattr(store, "set_state",
                        lambda k, v: marker_written.append(v) if v else None)   # the finally can't clear it
    with pytest.raises(SystemExit):
        sync(store, drive)
    monkeypatch.setattr(store, "set_state", real_set)
    real_set(drive_sync.READING_KEY, marker_written[-1])

    # "Restart": the marker is found, the file is marked and not read again.
    monkeypatch.setattr(drive_sync, "_crash_checked", False)
    drive.extract_calls.clear()
    monkeypatch.setattr(drive_sync, "extract_sections", as_sections(drive.extract))
    sync(store, drive)
    snap = store.snapshot()["huge"]
    assert snap["status"] == TOO_LARGE
    assert "huge" not in drive.extract_calls
    assert store.get_state(drive_sync.READING_KEY) is None

    # Editing the file again gives it another chance.
    drive.add("huge", "Huge deck.pptx", modified="2026-04-01T00:00:00Z", text=LONG)
    sync(store, drive)
    assert store.snapshot()["huge"]["status"] == INDEXED


def test_marker_is_cleared_after_normal_reads(store, drive):
    drive.add("a", "A.pdf", text=LONG)
    drive.add("bad", "Bad.pdf", text=ValueError("corrupt"))
    sync(store, drive)
    assert store.get_state(drive_sync.READING_KEY) is None


def test_small_files_are_read_before_big_ones(store, drive):
    drive.add("big", "Big.pdf", size=50_000_000, text=LONG)
    drive.add("small", "Small.pdf", size=1_000, text=LONG)
    drive.add("gdoc", "Doc", "application/vnd.google-apps.document", size=None, text=LONG)
    sync(store, drive)
    assert drive.extract_calls == ["gdoc", "small", "big"]


def test_full_sync_rereads_everything(store, drive):
    drive.add("a", "A.pdf", text=LONG)
    sync(store, drive)
    drive.extract_calls.clear()
    sync(store, drive, full=True)
    assert drive.extract_calls == ["a"]


def test_failed_files_are_retried_later_not_every_run(store, drive):
    drive.add("bad", "Broken.pdf", text=ValueError("timeout"))
    sync(store, drive)
    drive.extract_calls.clear()

    sync(store, drive)
    assert drive.extract_calls == []                     # too soon to retry

    with store.engine.begin() as conn:                   # pretend it failed 7 hours ago
        from app.db.schema import documents
        conn.execute(documents.update().values(
            synced_at=datetime.now(timezone.utc) - timedelta(hours=drive_sync.ERROR_RETRY_HOURS + 1)))
    store._snapshot = None                               # edited behind the store's back
    drive.text["bad"] = LONG
    sync(store, drive)
    assert drive.extract_calls == ["bad"]
    assert store.snapshot()["bad"]["status"] == INDEXED


def test_empty_listing_never_wipes_the_library(store, drive):
    drive.add("a", "A.pdf", text=LONG)
    sync(store, drive)
    drive.items.clear()                                  # e.g. folder unshared
    with pytest.raises(RuntimeError, match="empty"):
        sync(store, drive)
    assert set(store.snapshot()) == {"a"}


def test_search_refreshes_in_batches_during_big_syncs(store, drive, monkeypatch):
    monkeypatch.setattr(drive_sync, "REBUILD_EVERY", 3)
    for i in range(7):
        drive.add(f"d{i}", f"Doc {i}.pdf", text=LONG)
    batches = []
    sync(store, drive, on_batch=lambda: batches.append(len(store.snapshot())))
    assert batches == [3, 6]


def test_sync_from_env_records_result_and_errors(store, drive_service):
    drive = drive_service
    drive.add("a", "A.pdf", text=LONG)
    drive_sync.sync_from_env(store, settings=FOLDER_SETTINGS)
    assert '"added": 1' in store.get_state("last_sync")

    drive.items.clear()
    with pytest.raises(RuntimeError):
        drive_sync.sync_from_env(store, settings=FOLDER_SETTINGS)
    assert "empty" in store.get_state("last_sync")


def test_configured_source_prefers_folder():
    assert drive_sync.configured_source(make_settings()) is None
    sheet = make_settings(sheet_csv_url="https://example.com/sheet.csv")
    assert drive_sync.configured_source(sheet) == "sheet"
    both = make_settings(sheet_csv_url="https://example.com/sheet.csv", drive_folder_id="abc")
    assert drive_sync.configured_source(both) == "folder"


# ── END TO END: new upload becomes answerable ────────────────────────────────

@pytest.mark.parametrize("backend", BACKENDS)
def test_new_drive_upload_becomes_searchable(backend, make_store, drive_service):
    drive = drive_service
    services = make_services(make_store(backend), drive_folder_id="root")
    drive.add("a", "Existing.pdf", text=LONG)
    services.sync.run()
    assert services.library.search("zanzibar outreach") == []

    drive.add("z", "Zanzibar Outreach Report.pdf",
              text="The Zanzibar outreach report describes the island programme in detail. " * 3)
    services.sync.run()
    hits = services.library.search("zanzibar outreach")
    assert hits and hits[0]["file_name"] == "Zanzibar Outreach Report.pdf"
    assert not services.sync.progress["running"]


def test_overlapping_syncs_are_skipped(store, monkeypatch):
    from app.sync import runner
    services = make_services(store)
    called = []
    monkeypatch.setattr(runner, "sync_from_env", lambda *a, **k: called.append(1))
    services.sync.lock.acquire()
    try:
        services.sync.run()
    finally:
        services.sync.lock.release()
    assert called == []


# ── STORE (SQLite always; Postgres when TEST_DATABASE_URL is set) ────────────

@pytest.fixture(params=BACKENDS)
def any_store(request, make_store):
    return make_store(request.param, "s.db")


def test_store_roundtrip(any_store):
    doc = {"file_id": "x", "name": "Doc.pdf", "folder": "F", "mime_type": PDF,
           "drive_url": "https://drive.google.com/file/d/x/view", "modified_time": "t1",
           "status": INDEXED, "text": "hello\x00world"}         # NUL from PDF extraction
    any_store.upsert(doc)
    any_store.upsert({**doc, "modified_time": "t2", "text": "updated"})
    docs = any_store.all_documents()
    assert len(docs) == 1 and docs[0]["text"] == "updated" and docs[0]["modified_time"] == "t2"

    any_store.upsert({**doc, "file_id": "y", "text": "a\x00b"})
    assert next(d["text"] for d in any_store.all_documents() if d["file_id"] == "y") == "ab"

    any_store.update_metadata("x", "Renamed.pdf", "G", "https://drive.google.com/file/d/x/view")
    assert any_store.snapshot()["x"]["name"] == "Renamed.pdf"
    assert any_store.counts() == {INDEXED: 2}
    assert any_store.delete(["x", "missing"]) == 1

    any_store.set_state("k", "v1")
    any_store.set_state("k", "v2")
    assert any_store.get_state("k") == "v2" and any_store.get_state("nope") is None


def test_database_url_normalisation():
    from app.db.store import normalise_database_url as n
    assert n("postgres://u:p@h/db").startswith("postgresql+psycopg://")
    assert n("postgresql://u:p@h/db?sslmode=require") == "postgresql+psycopg://u:p@h/db?sslmode=require"
    assert n("").startswith("sqlite:///")


def test_raising_the_size_limit_reads_files_skipped_before(store, drive, monkeypatch):
    """A 98 MB slide deck skipped at the old limit is read once the limit is raised,
    without anyone having to edit the file."""
    monkeypatch.setattr(drive_sync, "MAX_FILE_MB", 1)
    drive.add("deck", "Stewarding AI ET Slides.pdf", size=5 * 1024 * 1024, text=LONG)
    drive.add("doc", "Manual.pdf", text=LONG)
    sync(store, drive)
    assert store.snapshot()["deck"]["status"] == TOO_LARGE

    drive.extract_calls.clear()
    sync(store, drive)                                   # same limit: still skipped, nothing re-read
    assert drive.extract_calls == []

    monkeypatch.setattr(drive_sync, "MAX_FILE_MB", 10)
    result = sync(store, drive)
    assert store.snapshot()["deck"]["status"] == INDEXED
    assert drive.extract_calls == ["deck"] and result.updated == 1


def test_files_of_a_newly_readable_type_are_read_without_an_edit(store, drive, monkeypatch):
    """An old .ppt stored as unsupported is read once the sync can read that type."""
    drive.add("old", "Vision Casting - Sept 21st.ppt", "application/vnd.ms-powerpoint", text=LONG)
    monkeypatch.setattr(drive_sync, "is_extractable", lambda mime: False)
    sync(store, drive)
    assert store.snapshot()["old"]["status"] == UNSUPPORTED

    monkeypatch.setattr(drive_sync, "is_extractable", lambda mime: True)
    sync(store, drive)
    assert store.snapshot()["old"]["status"] == INDEXED
