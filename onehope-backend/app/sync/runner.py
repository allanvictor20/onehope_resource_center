"""
app/sync/runner.py
──────────────────
Runs Drive syncs inside the web server (SYNC_MODE=inline, the original
setup): one at a time, with progress the status endpoint can show.
"""

import json
import logging
import threading
from dataclasses import asdict
from datetime import datetime, timezone
from typing import Optional

from app.config import Settings
from app.db.store import DocStore
from app.drive.sync import sync_from_env
from app.library import Library
from app.sync.steps import after_sync

logger = logging.getLogger(__name__)


class SyncRunner:
    def __init__(self, store: DocStore, library: Library, settings: Settings,
                 vectors=None, embedder=None):
        self.store = store
        self.library = library
        self.settings = settings
        self.vectors = vectors
        self.embedder = embedder
        self.lock = threading.Lock()
        self.progress: dict = {"running": False, "full": False, "started_at": None}
        self._last_sync: Optional[dict] = None
        self._first_run = True

    def run(self, full: bool = False) -> None:
        """Brings the store up to date with Drive. Safe to call from any
        thread: overlapping calls are skipped."""
        if not self.lock.acquire(blocking=False):
            logger.info("Sync already running, skipping.")
            return
        started = datetime.now(timezone.utc).isoformat()
        self.progress.update(running=True, full=full, started_at=started)
        try:
            # In memory mode the whole index is rebuilt every 25 files so new
            # uploads become searchable during a long first sync; in Postgres
            # mode only the catalogue needs refreshing (search reads the
            # database directly).
            on_batch = self.library.refresh if self.library.mode == "memory" else self.library.rebuild_from_store
            result = sync_from_env(self.store, full=full, on_batch=on_batch, settings=self.settings)
            self._last_sync = asdict(result)
            changed = after_sync(self.store, result.changed or result.failed, self.vectors,
                                 self.embedder, first_run=self._first_run)
            self._first_run = False
            if changed:
                self.library.refresh()
        except EnvironmentError as e:
            logger.warning(f"Drive sync is not configured: {e}")
            self._last_sync = {"started_at": started, "finished_at": None, "error": f"Not configured: {e}"}
        except Exception as e:
            logger.error(f"❌ Drive sync failed: {e}")
            self._last_sync = {"started_at": started, "finished_at": None, "error": str(e)[:500]}
        finally:
            self.progress["running"] = False
            self.lock.release()

    def last_sync(self) -> Optional[dict]:
        """The latest sync attempt. Read from the database only once after a
        restart (or when reload() is called), never on every request — the
        public health check is pinged every few minutes and must not keep a
        free database awake."""
        if self._last_sync is None:
            self.reload_last_sync()
        return self._last_sync or None

    def reload_last_sync(self) -> None:
        try:
            raw = self.store.get_state("last_sync")
            self._last_sync = json.loads(raw) if raw else {}
        except Exception:
            self._last_sync = {}
