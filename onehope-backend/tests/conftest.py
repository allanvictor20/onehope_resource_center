"""
Shared test fixtures. Uses a throw-away database filled with made-up sample
documents and a fake AI model, so tests never need Google, Groq or real
OneHope files.

Tests that use the `services` fixture run twice: on SQLite (in-memory search)
and, when TEST_DATABASE_URL points at a Postgres database, on Postgres
(search inside the database). The Postgres schema is wiped before each test.
"""

import os

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from app.config import Settings
from app.db.store import DocStore, INDEXED, MEDIA, normalise_database_url
from app.main import create_app
from app.services import build_services
from app.sync.steps import after_sync

BACKENDS = ["sqlite"] + (["postgres"] if os.environ.get("TEST_DATABASE_URL") else [])

PDF = "application/pdf"
PPTX = "application/vnd.openxmlformats-officedocument.presentationml.presentation"
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
MP4 = "video/mp4"


def _filler(n: int, tag: str) -> str:
    return " ".join(f"{tag}{i}" for i in range(n))


def _doc(file_id, name, text, mime=PDF, folder="Training", status=INDEXED):
    return {
        "file_id": file_id, "name": name, "folder": folder, "mime_type": mime,
        "drive_url": f"https://drive.google.com/file/d/{file_id}/view",
        "modified_time": "2026-01-01T00:00:00.000Z", "status": status, "text": text,
    }


MENTORSHIP_TEXT = " ".join(
    f"Section {i}. This sample mentorship manual explains how a mentor meets with young people "
    f"each week, listens well, and helps them grow. {_filler(120, f'm{i}x')}"
    for i in range(6)
)

SAMPLE_DOCS = [
    _doc("f-1for50-pdf", "📄 02_What is 1for50.pdf",
         "Sample text about the 1for50 approach used for testing search. "
         "The 1for50 model is described in this placeholder document. " + _filler(50, "a")),
    _doc("f-1for50-pptx", "📄 02_What is 1for50.pptx",
         "Slides version: 1for50 approach overview placeholder for tests. " + _filler(50, "b"), mime=PPTX),
    _doc("f-mentor", "📄 Mentorship Manual.pdf", MENTORSHIP_TEXT, folder="Mentorship"),
    _doc("f-mentor-copy", "📄 Mentorship Manual (1).pdf", MENTORSHIP_TEXT, folder="Mentorship"),
    _doc("f-spark", "📄 Spark Empowered Teacher.pptx",
         "Spark teacher training sample. A spark session prepares teachers to lead lessons. "
         + _filler(40, "c"), mime=PPTX),
    _doc("f-families", "📄 11_Engaging Families.pptx",
         "Engaging families sample text: parents and families are invited to take part. "
         + _filler(40, "d"), mime=PPTX),
    _doc("f-evangelism", "📄 Evangelism Guide.docx",
         "Evangelism guide sample: sharing the gospel with children clearly and kindly. "
         + _filler(40, "e"), mime=DOCX),
    _doc("f-film", "Jesus Film (Luganda).mp4", None, mime=MP4, folder="Movies", status=MEDIA),
]


# ── settings, fake model, services ────────────────────────────────────────────

def make_settings(**overrides) -> Settings:
    """Settings for tests: nothing read from the real environment that matters."""
    values = dict(
        _env_file=None, auth_disabled=True, rate_limit_per_minute=0, query_rewrite_model="",
        embeddings="off", sheet_csv_url="", drive_folder_id="", google_client_id="",
        allowed_domain="", admin_emails_raw="", groq_api_key="test-key", database_url="",
        sync_mode="inline", store_conversations=True, sync_github_token="", sync_github_repo="",
        sync_github_workflow="sync.yml", sync_github_ref="main",
        sync_state_file="", websites_file="",
    )
    values.update(overrides)
    return Settings(**values)


class FakeLLM:
    """Stands in for Groq. Records the messages each call was given."""

    def __init__(self):
        self.calls = []
        self.reply = ('{"needs_clarification": false, "answer": "1for50 is a mentoring approach.", '
                      '"suggestions": ["a", "b", "c", "d"]}')
        self.stream_pieces = ["Hello ", "there.\nFOLLOW-UPS:\n- One\n- Two\n- Three"]
        self.stream_error = None
        self.rewrite_result = None
        self.rewrites = []

    def client(self):
        return object()

    def complete(self, messages, max_tokens=1500):
        self.calls.append(messages)
        return self.reply

    def stream(self, messages, max_tokens=1500):
        self.calls.append(messages)
        for piece in self.stream_pieces:
            yield piece
        if self.stream_error is not None:
            raise self.stream_error

    def rewrite(self, history, message):
        self.rewrites.append((list(history), message))
        return self.rewrite_result


def reset_postgres(url: str) -> None:
    engine = create_engine(normalise_database_url(url))
    with engine.begin() as conn:
        conn.execute(text("DROP SCHEMA public CASCADE"))
        conn.execute(text("CREATE SCHEMA public"))
    engine.dispose()


@pytest.fixture
def make_store(tmp_path):
    """make_store("sqlite" | "postgres") → an empty, migrated DocStore.
    Every store's connections are closed when the test ends."""
    created = []

    def make(backend: str = "sqlite", name: str = "test.db") -> DocStore:
        if backend == "sqlite":
            store = DocStore(f"sqlite:///{tmp_path / name}")
        else:
            reset_postgres(os.environ["TEST_DATABASE_URL"])
            store = DocStore(os.environ["TEST_DATABASE_URL"])
        created.append(store)
        return store

    yield make
    for store in created:
        store.engine.dispose()


def make_services(store: DocStore, llm=None, **settings_overrides):
    services = build_services(make_settings(**settings_overrides), store=store, llm=llm or FakeLLM())
    after_sync(store, changed=True)       # passages, vocabulary, library version
    services.library.refresh()
    return services


def client_for(services) -> TestClient:
    # No 'with' block, so the lifespan (scheduler, sheet download) doesn't run.
    return TestClient(create_app(services=services))


@pytest.fixture(params=BACKENDS)
def backend(request):
    return request.param


@pytest.fixture
def services(backend, make_store):
    store = make_store(backend)
    for doc in SAMPLE_DOCS:
        store.upsert(dict(doc))
    svc = make_services(store)
    assert svc.library.ready
    return svc


@pytest.fixture
def client(services):
    return client_for(services)


@pytest.fixture
def fake_groq(services):
    return services.llm


def corrector_of(services):
    lib = services.library
    return lib.index.corrector if lib.mode == "memory" else lib.pg.corrector
