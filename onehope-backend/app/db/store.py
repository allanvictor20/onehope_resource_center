"""
app/db/store.py
───────────────
Durable storage for the documents synced from Google Drive.

The documents table holds every file found in the Drive folder — its
metadata, and the extracted text for files we can read. The chunks table
holds the same text cut into passages for search. Tables are created and
updated by the migrations (app/db/migrate.py) when the store is opened.

DATABASE_URL picks the database:
  • unset             → a local SQLite file (fine for development; on Render's
                         free tier it is wiped whenever the server restarts)
  • postgresql://...  → a hosted Postgres such as Neon or Supabase (production)
"""

import logging
import time
from datetime import datetime, timezone
from typing import Iterable, Optional

from sqlalchemy import create_engine, delete, func, insert, select, update
from sqlalchemy.exc import OperationalError

from app.config import BACKEND_DIR, get_settings
from app.core.chunking import chunk_sections
from app.core.text import searchable_title
from app.db.migrate import upgrade_database
from app.db.schema import chunks, documents, sync_state
from app.search.tokens import tokenize
from app.web.common import WEB_FOLDER, split_web_pages

logger = logging.getLogger(__name__)

DEFAULT_SQLITE_PATH = str(BACKEND_DIR / "resource_store.db")

# status values
INDEXED = "indexed"          # text extracted and searchable
MEDIA = "media"              # video/audio/image: findable by title only
UNSUPPORTED = "unsupported"  # file type we can't read
TOO_LARGE = "too_large"      # over MAX_FILE_MB
EMPTY = "empty"              # readable, but no text (e.g. scanned PDF)
ERROR = "error"              # extraction failed

def normalise_database_url(url: str) -> str:
    """Accepts the connection strings Neon/Supabase hand out and points
    SQLAlchemy at the psycopg (v3) driver."""
    url = (url or "").strip()
    if not url:
        return f"sqlite:///{DEFAULT_SQLITE_PATH}"
    for prefix in ("postgres://", "postgresql://"):
        if url.startswith(prefix):
            return "postgresql+psycopg://" + url[len(prefix):]
    return url


def _clean_text(value: Optional[str]) -> Optional[str]:
    # Postgres rejects NUL characters, which PDF extraction sometimes produces.
    return value.replace("\x00", "") if isinstance(value, str) else value


class DocStore:
    def __init__(self, url: Optional[str] = None):
        self.url = normalise_database_url(url if url is not None else get_settings().database_url)
        self.is_sqlite = self.url.startswith("sqlite")
        kwargs = {"future": True}
        if self.is_sqlite:
            kwargs["connect_args"] = {"check_same_thread": False}
        else:
            # Neon/Supabase close idle connections; check before use.
            kwargs.update(pool_pre_ping=True, pool_recycle=300, pool_size=3, max_overflow=2)
        self.engine = create_engine(self.url, **kwargs)
        self._open_with_retries()
        # This process is the only writer, so the file list can be cached in
        # memory. A sync where nothing changed then never touches the database,
        # which lets a free Neon/Supabase database sleep between changes.
        self._snapshot: Optional[dict] = None
        logger.info(f"Document store: {'SQLite (local file)' if self.is_sqlite else 'Postgres'}")

    def _open_with_retries(self, attempts: int = 4) -> None:
        """Runs the migrations, retrying if the connection drops. A free Neon
        database that has been asleep can close the very first connection
        while it wakes up."""
        for attempt in range(1, attempts + 1):
            try:
                upgrade_database(self.engine)
                return
            except OperationalError as e:
                if attempt == attempts:
                    raise
                wait = 3 * attempt
                logger.warning(f"Database connection failed ({str(e).splitlines()[0][:120]}); "
                               f"retrying in {wait}s ({attempt}/{attempts - 1})")
                self.engine.dispose()
                time.sleep(wait)

    # ── documents ─────────────────────────────────────────────────────────────

    _SNAPSHOT_KEYS = ("file_id", "name", "folder", "drive_url", "modified_time", "status", "synced_at", "error")

    def snapshot(self) -> dict:
        """file_id → metadata (no text) for every stored file; used to diff against Drive."""
        if self._snapshot is None:
            cols = [documents.c[k] for k in self._SNAPSHOT_KEYS]
            with self.engine.connect() as conn:
                self._snapshot = {r.file_id: dict(r._mapping) for r in conn.execute(select(*cols))}
        return {fid: dict(meta) for fid, meta in self._snapshot.items()}

    def upsert(self, doc: dict) -> None:
        row = {
            "file_id": doc["file_id"],
            "name": _clean_text(doc["name"]),
            "folder": _clean_text(doc.get("folder") or "General"),
            "drive_url": doc["drive_url"],
            "mime_type": doc.get("mime_type", ""),
            "modified_time": doc.get("modified_time", ""),
            "size_bytes": doc.get("size_bytes"),
            "status": doc["status"],
            "error": _clean_text(doc.get("error")),
            "text": _clean_text(doc.get("text")),
            "synced_at": datetime.now(timezone.utc),
        }
        passages = _passages_for(doc, row) if row["status"] == INDEXED and row["text"] else []
        # Portable upsert (works the same on SQLite and Postgres). The
        # document and its passages change together in one transaction.
        with self.engine.begin() as conn:
            exists = conn.execute(
                select(documents.c.file_id).where(documents.c.file_id == row["file_id"])
            ).first()
            if exists:
                conn.execute(update(documents).where(documents.c.file_id == row["file_id"]).values(**row))
            else:
                conn.execute(insert(documents).values(**row))
            conn.execute(delete(chunks).where(chunks.c.file_id == row["file_id"]))
            if passages:
                conn.execute(insert(chunks), passages)
        if self._snapshot is not None:
            self._snapshot[row["file_id"]] = {k: row[k] for k in self._SNAPSHOT_KEYS}

    def update_metadata(self, file_id: str, name: str, folder: str, drive_url: str) -> None:
        """Rename/move without re-extracting the text."""
        with self.engine.begin() as conn:
            conn.execute(update(documents).where(documents.c.file_id == file_id)
                         .values(name=_clean_text(name), folder=_clean_text(folder), drive_url=drive_url))
            conn.execute(update(chunks).where(chunks.c.file_id == file_id)
                         .values(title=searchable_title(_clean_text(name))))
        if self._snapshot is not None and file_id in self._snapshot:
            self._snapshot[file_id].update(name=_clean_text(name), folder=_clean_text(folder), drive_url=drive_url)

    def delete(self, file_ids: Iterable[str]) -> int:
        ids = list(file_ids)
        if not ids:
            return 0
        with self.engine.begin() as conn:
            # SQLite doesn't enforce the cascade by default, so passages are
            # removed explicitly.
            conn.execute(delete(chunks).where(chunks.c.file_id.in_(ids)))
            removed = conn.execute(delete(documents).where(documents.c.file_id.in_(ids))).rowcount
        if self._snapshot is not None:
            for fid in ids:
                self._snapshot.pop(fid, None)
        return removed

    def metadata(self) -> list:
        """Every stored file without its text, for the catalogue."""
        cols = [c for c in documents.c if c.name != "text"]
        with self.engine.connect() as conn:
            return [dict(r._mapping) for r in conn.execute(select(*cols).order_by(documents.c.name))]

    def all_documents(self) -> list:
        """Every stored file, with text, as plain dicts."""
        cols = [documents.c.file_id, documents.c.name, documents.c.folder, documents.c.drive_url,
                documents.c.mime_type, documents.c.modified_time, documents.c.status, documents.c.text]
        with self.engine.connect() as conn:
            return [dict(r._mapping) for r in conn.execute(select(*cols).order_by(documents.c.name))]

    def iter_documents(self, batch: int = 20):
        """Yields stored files one at a time (with text), so the whole library
        never has to be in memory at once."""
        cols = [documents.c.file_id, documents.c.name, documents.c.folder, documents.c.drive_url,
                documents.c.mime_type, documents.c.modified_time, documents.c.status]
        with self.engine.connect() as conn:
            ids = [r.file_id for r in conn.execute(select(documents.c.file_id).order_by(documents.c.name))]
        for i in range(0, len(ids), batch):
            part = ids[i:i + batch]
            with self.engine.connect() as conn:
                rows = conn.execute(select(*cols, documents.c.text)
                                    .where(documents.c.file_id.in_(part)).order_by(documents.c.name))
                found = [dict(r._mapping) for r in rows]
            yield from found
            del found

    def counts(self) -> dict:
        with self.engine.connect() as conn:
            rows = conn.execute(select(documents.c.status, func.count()).group_by(documents.c.status))
            return {status: n for status, n in rows}

    def recent(self, limit: int = 10) -> list:
        with self.engine.connect() as conn:
            rows = conn.execute(
                select(documents.c.name, documents.c.folder, documents.c.status, documents.c.synced_at)
                .order_by(documents.c.synced_at.desc()).limit(limit))
            return [{**dict(r._mapping), "synced_at": r.synced_at.isoformat() if r.synced_at else None}
                    for r in rows]

    # ── passages ──────────────────────────────────────────────────────────────

    def backfill_chunks(self) -> int:
        """Creates passages for searchable documents that have none — documents
        stored before the chunks table existed. Returns how many documents
        were filled in. Cheap when there is nothing to do."""
        has_chunks = select(chunks.c.file_id).where(chunks.c.file_id == documents.c.file_id).exists()
        with self.engine.connect() as conn:
            ids = [r.file_id for r in conn.execute(
                select(documents.c.file_id).where(documents.c.status == INDEXED, ~has_chunks))]
        for file_id in ids:
            with self.engine.begin() as conn:
                doc = conn.execute(select(documents.c.file_id, documents.c.name, documents.c.text)
                                   .where(documents.c.file_id == file_id)).first()
                if not doc or not doc.text:
                    continue
                passages = _passages_for({}, {"file_id": doc.file_id, "name": doc.name, "text": doc.text})
                conn.execute(delete(chunks).where(chunks.c.file_id == file_id))
                if passages:
                    conn.execute(insert(chunks), passages)
        if ids:
            logger.info(f"Created passages for {len(ids)} documents stored before passages existed")
        return len(ids)

    def refresh_chunk_titles(self) -> int:
        """Brings every passage's search title up to date with how titles are
        prepared now (see searchable_title). Returns how many documents changed."""
        with self.engine.connect() as conn:
            rows = conn.execute(
                select(documents.c.file_id, documents.c.name, chunks.c.title)
                .join(chunks, chunks.c.file_id == documents.c.file_id)
                # Website passages are titled by page, not by document.
                .where(~documents.c.folder.contains(WEB_FOLDER)).distinct()).all()
        stale = {}
        for r in rows:
            wanted = searchable_title(_clean_text(r.name))
            if r.title != wanted:
                stale[r.file_id] = wanted
        for file_id, title in stale.items():
            with self.engine.begin() as conn:
                conn.execute(update(chunks).where(chunks.c.file_id == file_id).values(title=title))
        if stale:
            logger.info(f"Updated the search titles of {len(stale)} documents")
        return len(stale)

    def chunk_count(self) -> int:
        with self.engine.connect() as conn:
            return conn.execute(select(func.count()).select_from(chunks)).scalar_one()

    def iter_chunk_texts(self, batch: int = 500):
        """Yields every passage's text, a batch at a time (for the vocabulary)."""
        last = 0
        while True:
            with self.engine.connect() as conn:
                rows = conn.execute(select(chunks.c.id, chunks.c.title, chunks.c.text)
                                    .where(chunks.c.id > last).order_by(chunks.c.id).limit(batch)).all()
            if not rows:
                return
            for r in rows:
                yield f"{r.title} {r.text}"
            last = rows[-1].id

    def build_vocabulary(self) -> list:
        """Every distinct word (4+ letters) in the passages, for the typo
        corrector. Kept in sync_state so the web server can load it without
        reading all the text."""
        words = set()
        for text in self.iter_chunk_texts():
            words.update(t for t in tokenize(text) if len(t) >= 4 and t.isalpha())
        return sorted(words)

    # ── sync state ────────────────────────────────────────────────────────────

    def get_state(self, key: str) -> Optional[str]:
        with self.engine.connect() as conn:
            row = conn.execute(select(sync_state.c.value).where(sync_state.c.key == key)).first()
            return row.value if row else None

    def set_state(self, key: str, value: Optional[str]) -> None:
        with self.engine.begin() as conn:
            if conn.execute(select(sync_state.c.key).where(sync_state.c.key == key)).first():
                conn.execute(update(sync_state).where(sync_state.c.key == key).values(value=value))
            else:
                conn.execute(insert(sync_state).values(key=key, value=value))


def _passages_for(doc: dict, row: dict) -> list:
    """Rows for the chunks table. Uses the extractor's sections (pages,
    slides) when the caller has them, otherwise the plain text.

    A "Website Information" document is cut page by page instead, each passage
    titled with its page: otherwise one passage could mix two countries'
    figures without saying which is which."""
    web_pages = split_web_pages(row["text"])
    if web_pages:
        rows = []
        for title, text in web_pages:
            for p in chunk_sections([(title, _clean_text(text))]):
                rows.append({"file_id": row["file_id"], "ordinal": len(rows), "title": title,
                             "location": title, "text": p["text"]})
        return rows
    sections = doc.get("sections") or [(None, row["text"])]
    sections = [(label, _clean_text(text)) for label, text in sections]
    title = searchable_title(row["name"])
    return [{"file_id": row["file_id"], "ordinal": p["ordinal"], "title": title,
             "location": p["location"], "text": p["text"]}
            for p in chunk_sections(sections) if p["text"].strip()]
