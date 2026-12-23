"""
app/library.py
──────────────
Everything the chat endpoint needs to know about the library, in one object:

  • passage search — in memory (SQLite) or inside Postgres;
  • the catalogue — every file by title, enriched by the optional resource
    sheet, which is refreshed every 30 minutes;
  • counts for the status endpoints.

refresh() reloads it all from the document store after a sync. When another
process does the syncing (SYNC_MODE=external), refresh_if_changed() notices
the new "library_version" the worker writes and reloads.
"""

import json
import logging
import threading
import time
from typing import Optional

from app.config import Settings
from app.core.kinds import kind_of
from app.core.text import doc_key
from app.db.store import INDEXED, DocStore
from app.drive.reader import extract_file_id
from app.drive.sheet import fetch_sheet, sheet_to_catalog
from app.memutil import release_memory, rss_mb
from app.search.catalog import Catalog
from app.search.index import SearchIndex
from app.search.postgres import VOCABULARY_KEY, PostgresSearch
from app.web.common import WEB_CHECKED_KEY, is_web_id

logger = logging.getLogger(__name__)

SHEET_CACHE_TTL = 1800
SHEET_RETRY_SECONDS = 300
VERSION_KEY = "library_version"



# Shown to the AI next to a catalogue title, so it never guesses at contents
# it was never given.
UNREAD_REASONS = {
    "too_large": "contents not read: the file is too large",
    "empty": "contents not read: no selectable text (probably scanned or image-only pages)",
    "error": "contents not read: the file could not be opened",
}

class Library:
    def __init__(self, store: DocStore, settings: Settings, vectors=None, embedder=None):
        self.store = store
        self.settings = settings
        self.mode = "memory" if store.is_sqlite else "postgres"
        self.index = SearchIndex([])
        self.pg = None if self.mode == "memory" else PostgresSearch(store.engine, vectors, embedder)
        self.catalog = Catalog([])
        self.doc_meta: list = []
        self.websites_checked: dict = {}        # site name → when it was last read
        self.version: Optional[str] = None
        self._refresh_lock = threading.Lock()
        self._sheet_lock = threading.Lock()
        self.sheet_cache: dict = {"entries": [], "last_fetched": 0.0, "loaded": False}

    # ── loading ───────────────────────────────────────────────────────────────

    def refresh(self) -> None:
        """Reloads search and the catalogue from the store, then swaps them in."""
        with self._refresh_lock:
            t0 = time.time()
            self.version = self.store.get_state(VERSION_KEY)
            try:
                self.websites_checked = json.loads(self.store.get_state(WEB_CHECKED_KEY) or "{}")
            except ValueError:
                self.websites_checked = {}
            if self.mode == "memory":
                meta = []

                def documents():
                    for d in self.store.iter_documents():
                        meta.append({k: v for k, v in d.items() if k != "text"})
                        yield d

                new_index = SearchIndex(documents())
                self.doc_meta = meta
                self.index = new_index
                del new_index
            else:
                self.doc_meta = self.store.metadata()
                self.pg.refresh(self.store.get_state(VOCABULARY_KEY))
            self.rebuild_catalog()
            release_memory()
            logger.info(f"Search ready ({self.mode}): {self.num_docs} searchable documents, "
                        f"{self.num_chunks} passages, {len(self.doc_meta)} files in catalogue "
                        f"({time.time() - t0:.1f}s, memory {rss_mb()} MB)")

    def rebuild_from_store(self) -> None:
        """A lighter refresh during a long sync: in Postgres mode search reads
        the database directly, so only the file list and counts are reloaded."""
        if self.mode == "memory":
            self.refresh()
            return
        with self._refresh_lock:
            self.doc_meta = self.store.metadata()
            self.pg.total_chunks = self.store.chunk_count()
            self.rebuild_catalog()

    def refresh_if_changed(self) -> bool:
        """Reloads only if a sync elsewhere changed the library."""
        try:
            current = self.store.get_state(VERSION_KEY)
        except Exception as e:
            logger.warning(f"Could not check for library changes: {e}")
            return False
        if current == self.version:
            return False
        logger.info("Library changed since last load — refreshing.")
        self.refresh()
        return True

    # ── searching ─────────────────────────────────────────────────────────────

    def search(self, query: str, websites: bool = False) -> list:
        if self.mode == "memory":
            return self.index.search(query, websites=websites)
        return self.pg.search(query, websites=websites)

    @property
    def has_websites(self) -> bool:
        return bool(self.websites_checked)

    def document_passages(self, file_id: str, query: str, limit: int, overview: bool) -> list:
        if self.mode == "memory":
            return self.index.document_passages(file_id, query, limit, overview)
        return self.pg.document_passages(file_id, query, limit, overview)

    @property
    def ready(self) -> bool:
        return self.index.ready if self.mode == "memory" else self.pg.ready

    @property
    def num_chunks(self) -> int:
        return self.index.num_chunks if self.mode == "memory" else self.pg.total_chunks

    @property
    def num_docs(self) -> int:
        if self.mode == "memory":
            return self.index.num_docs
        return len({doc_key(d["name"]) for d in self.doc_meta if d.get("status") == INDEXED})

    @property
    def meaning_search_on(self) -> bool:
        return bool(self.pg and self.pg.meaning_search_on)

    # ── catalogue ─────────────────────────────────────────────────────────────

    def rebuild_catalog(self) -> None:
        sheet_by_id = {}
        for entry in self.sheet_cache["entries"]:
            fid = extract_file_id(entry["drive_url"])
            if fid:
                sheet_by_id[fid] = entry

        entries, seen = [], set()
        for d in self.doc_meta:
            sheet = sheet_by_id.get(d["file_id"], {})
            kind = kind_of(d.get("mime_type"), d["name"])
            details = "; ".join(x for x in (kind, sheet.get("details", "")) if x)
            entries.append({"file_name": d["name"], "drive_url": d["drive_url"],
                            "folder": d.get("folder") or "General", "details": details, "kind": kind,
                            "web": is_web_id(d["file_id"]),
                            "unread": UNREAD_REASONS.get(d.get("status"), "")})
            seen.add(d["file_id"])
        # Sheet rows pointing outside the synced folder still show up by title.
        for fid, entry in sheet_by_id.items():
            if fid not in seen:
                entries.append(entry)
        self.catalog = Catalog(entries)

    def get_catalog(self) -> Catalog:
        """The catalogue, refreshing the optional sheet details every 30 minutes."""
        url = self.settings.sheet_csv_url
        if not url:
            return self.catalog
        cache = self.sheet_cache
        if cache["loaded"] and time.time() - cache["last_fetched"] < SHEET_CACHE_TTL:
            return self.catalog
        if not self._sheet_lock.acquire(blocking=False):
            return self.catalog
        try:
            entries = sheet_to_catalog(fetch_sheet(url, timeout=20))
            cache.update(entries=entries, last_fetched=time.time(), loaded=True)
            self.rebuild_catalog()
            logger.info(f"Resource sheet refreshed: {len(entries)} rows")
        except Exception as e:
            # Keep serving the stale copy, but retry in 5 minutes rather than 30.
            logger.error(f"Failed to fetch sheet: {e}")
            cache["last_fetched"] = time.time() - SHEET_CACHE_TTL + SHEET_RETRY_SECONDS
        finally:
            self._sheet_lock.release()
        return self.catalog
