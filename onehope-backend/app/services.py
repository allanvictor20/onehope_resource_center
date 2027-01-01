"""
app/services.py
───────────────
Everything one running server needs, built once at start-up and handed to
each request — instead of the global variables main.py used to keep. Tests
build their own Services with a throw-away database and a fake AI model.
"""

import logging
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Optional

from app.config import Settings
from app.db.chats import ChatStore
from app.db.store import DocStore
from app.library import Library
from app.llm.groq import LLM
from app.search.embeddings import build_embedder
from app.search.vectors import VectorStore
from app.search.rerank import GroqReranker
from app.sync.runner import SyncRunner
from app.sync.watch import DriveWatcher

logger = logging.getLogger(__name__)

CHANGE_CHECK_SECONDS = 60


class RateLimiter:
    """At most N questions per user per minute (N = RATE_LIMIT_PER_MINUTE)."""

    def __init__(self):
        self.windows = defaultdict(deque)
        self.lock = threading.Lock()

    def check(self, key: str, per_minute: int) -> Optional[int]:
        """None if allowed, otherwise seconds to wait."""
        if per_minute <= 0:
            return None
        now = time.time()
        with self.lock:
            window = self.windows[key]
            while window and now - window[0] > 60:
                window.popleft()
            if len(window) >= per_minute:
                return int(60 - (now - window[0])) + 1
            window.append(now)
        return None


@dataclass
class Services:
    settings: Settings
    store: DocStore
    library: Library
    sync: SyncRunner
    llm: LLM
    chats: Optional[ChatStore] = None
    embedder: object = None
    vectors: Optional[VectorStore] = None
    rate_limiter: RateLimiter = field(default_factory=RateLimiter)
    drive_watcher: Optional[DriveWatcher] = None
    _last_change_check: float = 0.0

    def watch_drive(self) -> None:
        """Someone is using the app: start the GitHub sync if Drive changed
        (see app/sync/watch.py). Returns immediately."""
        if self.drive_watcher is not None:
            self.drive_watcher.poke()

    def check_for_library_changes(self) -> None:
        """With SYNC_MODE=external another process syncs Drive. This checks
        (at most once a minute, and only when someone is using the app) whether
        it changed the library, and reloads if so. A background timer isn't
        used, so an idle free database is never woken."""
        if self.settings.sync_mode != "external":
            return
        now = time.time()
        if now - self._last_change_check < CHANGE_CHECK_SECONDS:
            return
        self._last_change_check = now
        if self.library.refresh_if_changed():
            self.sync.reload_last_sync()


def build_services(settings: Settings, store: Optional[DocStore] = None, llm: Optional[LLM] = None) -> Services:
    store = store or DocStore(settings.database_url)

    embedder = build_embedder(settings)
    vectors = None
    if embedder is not None:
        if store.is_sqlite:
            logger.warning("EMBEDDINGS=local needs a Postgres database (DATABASE_URL); meaning search is off.")
            embedder = None
        else:
            vectors = VectorStore(store.engine, embedder.dims, embedder.name)
            if not vectors.ensure():
                embedder, vectors = None, None

    library = Library(store, settings, vectors, embedder)
    llm = llm or LLM(settings)
    if settings.rerank_model and settings.groq_api_key and library.pg is not None:
        library.pg.reranker = GroqReranker(llm, settings.rerank_model)
    return Services(
        drive_watcher=DriveWatcher(settings, lambda: library.doc_meta),
        settings=settings,
        store=store,
        library=library,
        sync=SyncRunner(store, library, settings, vectors, embedder),
        llm=llm,
        chats=ChatStore(store.engine) if settings.store_conversations else None,
        embedder=embedder,
        vectors=vectors,
    )
