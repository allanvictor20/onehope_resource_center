"""
Search by meaning with the real embedding model and pgvector. Needs internet
(the model is downloaded from Hugging Face) and a Postgres database with the
pgvector extension, so it runs in the GitHub test workflow:
    RUN_EMBEDDING_TESTS=1 TEST_DATABASE_URL=postgresql://... pytest tests/test_embeddings.py
"""

import os

import pytest

from app.db.store import INDEXED
from app.sync.steps import after_sync
from tests.conftest import BACKENDS, make_services

pytestmark = pytest.mark.skipif(
    not os.environ.get("RUN_EMBEDDING_TESTS") or "postgres" not in BACKENDS,
    reason="needs RUN_EMBEDDING_TESTS=1 and TEST_DATABASE_URL (Postgres with pgvector)")

FILLER = " ".join(f"note{i}" for i in range(40))


def _doc(file_id, name, text):
    return {"file_id": file_id, "name": name, "folder": "F", "mime_type": "application/pdf",
            "drive_url": f"https://drive.google.com/file/d/{file_id}/view",
            "modified_time": "t", "status": INDEXED, "text": text}


def test_meaning_search_finds_differently_worded_answers(make_store):
    store = make_store("postgres", "emb.db")
    for d in [
        _doc("youth", "Youth Mentorship.pdf",
             "Adults walk alongside adolescents every week, helping young people grow in faith. " + FILLER),
        _doc("budget", "Printing Budget 2026.pdf",
             "Paper, ink and delivery costs for the printing department this year. " + FILLER),
        _doc("spark", "Spark Teacher Guide.pdf",
             "Spark sessions prepare classroom teachers to lead Bible lessons. " + FILLER),
    ]:
        store.upsert(d)
    services = make_services(store, embeddings="local")
    assert services.embedder is not None and services.vectors is not None and services.vectors.ready
    after_sync(store, changed=True, vectors=services.vectors, embedder=services.embedder)
    services.library.refresh()
    assert services.library.meaning_search_on
    assert services.vectors.count() == store.chunk_count()

    # No words in common with the youth document, but the same meaning.
    hits = services.library.search("how do I disciple teenagers")
    assert hits and hits[0]["file_name"] == "Youth Mentorship.pdf"

    # Replacing a document drops its old embeddings; the next sync makes new ones.
    store.upsert(_doc("budget", "Printing Budget 2026.pdf", "Updated costs for paper and ink. " + FILLER))
    assert services.vectors.count() == store.chunk_count() - 1
    after_sync(store, changed=True, vectors=services.vectors, embedder=services.embedder)
    assert services.vectors.count() == store.chunk_count()
