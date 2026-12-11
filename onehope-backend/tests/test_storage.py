"""
Database upgrades, passages and saved conversations — on SQLite always, and
on Postgres when TEST_DATABASE_URL is set.
"""

import os
import zipfile
from datetime import datetime, timezone

import pytest
from sqlalchemy import (Column, DateTime, Integer, MetaData, String, Table, Text, create_engine,
                        inspect, select, text)

from app.core.chunking import chunk_sections, chunk_text, describe_location
from app.db.chats import ChatStore
from app.db.schema import chunks
from app.db.store import EMPTY, INDEXED, MEDIA, DocStore, normalise_database_url
from app.drive import reader
from app.sync.steps import after_sync
from tests.conftest import BACKENDS, reset_postgres

FIX = os.path.join(os.path.dirname(__file__), "fixtures")
PDF = "application/pdf"


def _doc(file_id, name, text, status=INDEXED, sections=None):
    doc = {"file_id": file_id, "name": name, "folder": "F", "mime_type": PDF,
           "drive_url": f"https://drive.google.com/file/d/{file_id}/view",
           "modified_time": "t1", "status": status, "text": text}
    if sections is not None:
        doc["sections"] = sections
    return doc


def _passages(store, file_id):
    with store.engine.connect() as conn:
        return [dict(r._mapping) for r in conn.execute(
            select(chunks).where(chunks.c.file_id == file_id).order_by(chunks.c.ordinal))]


@pytest.fixture(params=BACKENDS)
def store(request, make_store):
    return make_store(request.param, "storage.db")


# ── UPGRADING A DATABASE MADE BY THE OLD CODE ─────────────────────────────────

def _old_schema():
    """The tables exactly as the original doc_store.py created them."""
    md = MetaData()
    Table("documents", md,
          Column("file_id", String(128), primary_key=True), Column("name", Text, nullable=False),
          Column("folder", Text, nullable=False, default="General"), Column("drive_url", Text, nullable=False),
          Column("mime_type", String(255), nullable=False, default=""),
          Column("modified_time", String(64), nullable=False, default=""),
          Column("size_bytes", Integer, nullable=True), Column("status", String(32), nullable=False),
          Column("error", Text, nullable=True), Column("text", Text, nullable=True),
          Column("synced_at", DateTime(timezone=True), nullable=False))
    Table("sync_state", md, Column("key", String(64), primary_key=True), Column("value", Text, nullable=True))
    return md


@pytest.mark.parametrize("backend", BACKENDS)
def test_existing_database_is_adopted_and_backfilled(backend, tmp_path):
    if backend == "sqlite":
        url = f"sqlite:///{tmp_path / 'old.db'}"
    else:
        url = os.environ["TEST_DATABASE_URL"]
        reset_postgres(url)
    engine = create_engine(normalise_database_url(url))
    md = _old_schema()
    md.create_all(engine)
    words = " ".join(f"word{i}" for i in range(700))
    with engine.begin() as conn:
        conn.execute(md.tables["documents"].insert(), [
            {"file_id": "old-1", "name": "Old Manual.pdf", "folder": "F", "drive_url": "u", "mime_type": PDF,
             "modified_time": "t", "status": INDEXED, "text": words, "synced_at": datetime.now(timezone.utc)},
            {"file_id": "old-film", "name": "Film.mp4", "folder": "F", "drive_url": "u2", "mime_type": "video/mp4",
             "modified_time": "t", "status": MEDIA, "text": None, "synced_at": datetime.now(timezone.utc)},
        ])
        conn.execute(md.tables["sync_state"].insert(), [{"key": "last_sync", "value": '{"added": 2}'}])
    engine.dispose()

    store = DocStore(url)                      # runs the migrations
    try:
        tables = set(inspect(store.engine).get_table_names())
        assert {"documents", "sync_state", "chunks", "conversations", "messages", "alembic_version"} <= tables
        assert {d["file_id"] for d in store.all_documents()} == {"old-1", "old-film"}
        assert store.get_state("last_sync") == '{"added": 2}'
        assert _passages(store, "old-1") == []         # nothing until the next sync

        assert after_sync(store, changed=False, first_run=True)    # backfills
        passages = _passages(store, "old-1")
        assert [p["text"] for p in passages] == chunk_text(words)
        assert all(p["title"] == "Old Manual" and p["location"] is None for p in passages)
        assert _passages(store, "old-film") == []

        DocStore(url).engine.dispose()          # opening again is a no-op
        with store.engine.connect() as conn:
            assert conn.execute(text("SELECT count(*) FROM alembic_version")).scalar_one() == 1
    finally:
        store.engine.dispose()


# ── PASSAGES ──────────────────────────────────────────────────────────────────

def test_passages_follow_the_document(store):
    sections = [(("Page", 1), "alpha " * 200), (("Page", 2), "beta " * 200), (("Page", 3), "gamma " * 50)]
    joined = "\n".join(t for _, t in sections)
    store.upsert(_doc("d", "📄 Manual.pdf", joined, sections=sections))
    passages = _passages(store, "d")
    assert [p["text"] for p in passages] == chunk_text(joined)
    assert [p["location"] for p in passages] == ["Pages 1–2", "Pages 2–3"]
    assert passages[0]["title"] == "Manual"

    store.update_metadata("d", "Renamed Manual.pdf", "G", "u")
    assert {p["title"] for p in _passages(store, "d")} == {"Renamed Manual"}

    store.upsert(_doc("d", "Renamed Manual.pdf", "short new text " * 30))
    assert [p["text"] for p in _passages(store, "d")] == chunk_text("short new text " * 30)

    store.upsert(_doc("d", "Renamed Manual.pdf", None, status=EMPTY))
    assert _passages(store, "d") == []

    store.upsert(_doc("d", "Back.pdf", "words " * 100))
    store.delete(["d"])
    assert _passages(store, "d") == [] and store.chunk_count() == 0


def test_vocabulary_has_library_words(store):
    store.upsert(_doc("d", "Spark Teacher Guide.pdf", "Mentorship sessions for young people " * 20))
    vocab = store.build_vocabulary()
    assert {"spark", "teacher", "mentorship", "sessions", "young", "people"} <= set(vocab)
    assert all(len(w) >= 4 and w.isalpha() for w in vocab)


def test_location_descriptions():
    assert describe_location([("Page", 3)] * 5) == "Page 3"
    assert describe_location([("Page", 3), ("Page", 4), ("Page", 5)]) == "Pages 3–5"
    assert describe_location([("Slide", 7), None]) == "Slide 7"
    assert describe_location(["Sheet: Budget", "Sheet: Budget"]) == "Sheet: Budget"
    assert describe_location(["Sheet: A", "Sheet: B"]) == "Sheet: A – Sheet: B"
    assert describe_location([None, None]) is None


def test_section_chunks_match_plain_chunks():
    sections = [(("Slide", i), f"slide{i} " * (37 * i)) for i in range(1, 12)]
    joined = "\n".join(t for _, t in sections)
    assert [c["text"] for c in chunk_sections(sections)] == chunk_text(joined)
    assert chunk_sections([]) == [] and chunk_sections([(None, "")]) == []


# ── SLIDE ORDER ───────────────────────────────────────────────────────────────

def test_slides_follow_presentation_order_not_file_names(tmp_path):
    """After slides are reordered in PowerPoint, slide2.xml can come first."""
    src = os.path.join(FIX, "sample.pptx")
    dst = tmp_path / "reordered.pptx"
    with zipfile.ZipFile(src) as zin, zipfile.ZipFile(dst, "w") as zout:
        for item in zin.infolist():
            data = zin.read(item.filename)
            if item.filename == "ppt/presentation.xml":
                xml = data.decode("utf-8")
                ids = [p for p in xml.split("<p:sldId ")[1:]]
                assert len(ids) == 2
                first, second = ("<p:sldId " + ids[0]).split("/>")[0] + "/>", ("<p:sldId " + ids[1]).split("/>")[0] + "/>"
                xml = xml.replace(first, "@@FIRST@@").replace(second, first).replace("@@FIRST@@", second)
                data = xml.encode("utf-8")
            zout.writestr(item, data)
    sections = reader.extract_sections_from_path(str(dst), "pptx")
    assert [label for label, _ in sections] == [("Slide", 1), ("Slide", 2)]
    assert "Second slide" in sections[0][1] and "Spark Teacher Training" in sections[1][1]


def test_sections_carry_page_and_slide_labels():
    pdf = reader.extract_sections_from_path(os.path.join(FIX, "sample.pdf"), "pdf")
    assert [label for label, _ in pdf] == [("Page", 1), ("Page", 2)]
    xlsx = reader.extract_sections_from_path(os.path.join(FIX, "sample.xlsx"), "xlsx")
    assert xlsx[0][0] == "Sheet: Budget" and xlsx[0][1].startswith("[Sheet: Budget]")


# ── SAVED CONVERSATIONS ───────────────────────────────────────────────────────

def test_conversations_are_private_to_their_owner(store):
    chats = ChatStore(store.engine)
    conv = chats.create("ann@onehope.net", "What is the Spark programme and who runs it in Gulu?")
    chats.add_message(conv, "user", "What is Spark?")
    answer_id = chats.add_message(conv, "assistant", "Spark is…", [{"file_name": "Spark.pdf"}], ["More?"])

    assert [c["id"] for c in chats.list_for("ann@onehope.net")] == [conv]
    assert chats.list_for("ann@onehope.net")[0]["title"].endswith("…")
    assert chats.list_for("bob@onehope.net") == []
    assert chats.get("bob@onehope.net", conv) is None
    assert chats.history("bob@onehope.net", conv, 10) == []
    assert not chats.rate("bob@onehope.net", answer_id, 1)
    assert not chats.delete("bob@onehope.net", conv)

    full = chats.get("ann@onehope.net", conv)
    assert [m["role"] for m in full["messages"]] == ["user", "assistant"]
    assert full["messages"][1]["sources"] == [{"file_name": "Spark.pdf"}]
    assert chats.history("ann@onehope.net", conv, 1) == [{"role": "assistant", "content": "Spark is…"}]

    assert chats.rate("ann@onehope.net", answer_id, -1, "missing the Gulu details")
    assert not chats.rate("ann@onehope.net", answer_id - 1, 1)        # questions can't be rated
    assert chats.feedback_summary() == {"helpful": 0, "not_helpful": 1}
    assert chats.delete("ann@onehope.net", conv) and chats.list_for("ann@onehope.net") == []


def test_browser_chats_can_be_imported(store):
    chats = ChatStore(store.engine)
    n = chats.import_local("ann@onehope.net", [
        {"title": "Films", "messages": [{"role": "user", "content": "films?"},
                                         {"role": "assistant", "content": "Lumo", "sources": [{"file_name": "L"}]}]},
        {"title": "Empty", "messages": [{"role": "user", "content": "   "}]},
    ])
    assert n == 1
    again = chats.import_local("ann@onehope.net", [
        {"title": "Films", "messages": [{"role": "user", "content": "films?"}]}])
    assert again == 0                                    # already there: not duplicated
    (only,) = chats.list_for("ann@onehope.net")
    assert only["title"] == "Films"
    assert [m["content"] for m in chats.get("ann@onehope.net", only["id"])["messages"]] == ["films?", "Lumo"]


def test_search_titles_split_joined_words_and_are_refreshed(store):
    from app.core.text import searchable_title
    assert searchable_title("CatalyzeExpressionVDSApril2025.pdf") == \
        "Catalyze Expression VDS April 2025 CatalyzeExpressionVDSApril2025"
    assert searchable_title("📄 02_What is 1for50.pptx") == "02 What is 1 for 50 02_What is 1for50"
    assert searchable_title("Lumo Trailer.mp4") == "Lumo Trailer"

    store.upsert(_doc("c", "CatalyzeExpressionVDSApril2025.pdf", "Expressions of the value development scale. " * 30))
    assert {p["title"] for p in _passages(store, "c")} == {searchable_title("CatalyzeExpressionVDSApril2025.pdf")}
    with store.engine.begin() as conn:                 # as stored by the previous version
        conn.execute(chunks.update().values(title="CatalyzeExpressionVDSApril2025.pdf"))
    assert store.refresh_chunk_titles() == 1
    assert store.refresh_chunk_titles() == 0             # nothing left to do
    assert "catalyze" in store.build_vocabulary()
