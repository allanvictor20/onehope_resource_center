"""
app/sync/steps.py
─────────────────
The steps after a Drive sync, shared by the web server (SYNC_MODE=inline)
and the separate worker (SYNC_MODE=external):

  1. passages for any searchable document that has none (documents stored
     before passages existed);
  2. the vocabulary for the typo corrector, when the library changed;
  3. embeddings for passages that lack one (only when EMBEDDINGS=local);
  4. a new "library_version", which tells web servers to reload.
"""

import json
import logging
from datetime import datetime, timezone

from app.db.store import DocStore
from app.library import VERSION_KEY
from app.search.postgres import VOCABULARY_KEY
from app.search.vectors import embed_missing

logger = logging.getLogger(__name__)

RUNNING_KEY = "sync_running"
LAST_SYNC_KEY = "last_sync"


def after_sync(store: DocStore, changed: bool, vectors=None, embedder=None,
               first_run: bool = True) -> bool:
    """Returns True if anything changed that web servers should reload.

    When nothing changed and this isn't the first run since start-up, this
    returns at once without touching the database — a free Neon database
    then stays asleep and its monthly compute allowance isn't used up."""
    if not changed and not first_run:
        return False
    backfilled = store.backfill_chunks()
    retitled = store.refresh_chunk_titles()
    changed = changed or bool(backfilled) or bool(retitled)
    # The in-memory search (SQLite) builds its own vocabulary.
    if not store.is_sqlite and (changed or store.get_state(VOCABULARY_KEY) is None):
        store.set_state(VOCABULARY_KEY, json.dumps(store.build_vocabulary()))
        changed = True
    if vectors is not None and embedder is not None:
        if not vectors.ready:
            vectors.ensure()
        if embed_missing(vectors, embedder):
            changed = True
    if changed:
        store.set_state(VERSION_KEY, datetime.now(timezone.utc).isoformat())
    return changed


def mark_running(store: DocStore, full: bool) -> None:
    store.set_state(RUNNING_KEY, json.dumps(
        {"started_at": datetime.now(timezone.utc).isoformat(), "full": full}))


def clear_running(store: DocStore) -> None:
    store.set_state(RUNNING_KEY, None)


def running_info(store: DocStore, max_hours: float = 2.0):
    """The worker's "sync in progress" marker, ignoring stale ones (a worker
    that was killed never clears it)."""
    try:
        raw = store.get_state(RUNNING_KEY)
        if not raw:
            return None
        info = json.loads(raw)
        started = datetime.fromisoformat(info["started_at"])
        if (datetime.now(timezone.utc) - started).total_seconds() > max_hours * 3600:
            return None
        return info
    except Exception:
        return None
