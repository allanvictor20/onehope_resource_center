"""
app/sync/worker.py
──────────────────
The separate sync worker. Run by the scheduled GitHub Actions workflow
(.github/workflows/sync.yml) when SYNC_MODE=external, or by hand:

    cd onehope-backend
    python -m app.sync            # read new/changed files, drop deleted ones
    python -m app.sync --full     # re-read every file

It writes to the same Postgres database the web server reads, then bumps the
"library_version" so the web server reloads on its next question. Running
here instead of inside the web server means reading big PDFs (and creating
embeddings) never competes with people asking questions for the server's
512 MB of memory.

Keeping a free database asleep
  Each run first lists Drive (no database needed) and compares a fingerprint
  of the listing with the one saved by the previous run (SYNC_STATE_FILE,
  kept between runs by the workflow's cache). If nothing changed, the run
  ends without connecting to the database at all. Files that failed to read
  are still retried every few hours, as before.
"""

import json
import logging
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from app.config import Settings, get_settings
from app.db.store import ERROR, DocStore
from app.drive.reader import get_drive_service
from app.drive.sync import ERROR_RETRY_HOURS, list_configured, listing_fingerprint, sync_from_env
from app.search.embeddings import build_embedder
from app.search.vectors import VectorStore
from app.web.common import load_sites
from app.web.sync import WebResult, is_due, remember, sync_websites
from app.sync.steps import after_sync, clear_running, mark_running

logger = logging.getLogger("app.sync")


def _load_state(path: str) -> dict:
    try:
        return json.loads(Path(path).read_text()) if path else {}
    except (OSError, ValueError):
        return {}


def _save_state(path: str, state: dict) -> None:
    if path:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text(json.dumps(state))


def can_skip(previous: dict, fingerprint: str, full: bool, now: Optional[datetime] = None) -> bool:
    """True when Drive is exactly as the last complete run left it and no
    failed file is due for another try."""
    if full or not previous or previous.get("fingerprint") != fingerprint:
        return False
    retry_after = previous.get("retry_after")
    if retry_after:
        now = now or datetime.now(timezone.utc)
        if now >= datetime.fromisoformat(retry_after):
            return False
    return True


# Bump when the way passages are prepared for search changes, so the next run
# reaches the database and updates them even if Drive itself is unchanged.
SEARCH_FORMAT = "3"     # 2: searchable titles; 3: old .ppt/.doc/.xls and .csv/.txt are read


def _settings_marker(settings: Settings) -> str:
    """Settings that change what gets stored; changing one forces a real run."""
    return f"{SEARCH_FORMAT}|{settings.embeddings}|{settings.embedding_model}|{settings.max_file_mb}"


def _read_websites(store: DocStore, sites: list, vectors, embedder) -> WebResult:
    try:
        web = sync_websites(store, sites)
    except Exception as e:
        logger.error(f"Reading the websites failed: {e}")
        return WebResult(failed_sites=[s.label for s in sites])
    # Always tell the web server to reload: even when no page changed, the
    # "last read" date shown with website answers did.
    after_sync(store, True, vectors, embedder, first_run=True)
    return web


def main(argv=None, settings: Optional[Settings] = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s",
                        handlers=[logging.StreamHandler(sys.stdout)])
    full = "--full" in argv
    settings = settings or get_settings()
    if settings.sync_source is None:
        logger.error("Set DRIVE_FOLDER_ID (recommended) or SHEET_CSV_URL to sync documents.")
        return 1

    # 1. List Drive — no database involved yet.
    try:
        service = get_drive_service(settings.google_service_account_json)
        remote = list_configured(service, settings)
    except Exception as e:
        logger.error(f"Could not list Drive: {e}")
        return 1
    fingerprint = listing_fingerprint(remote, _settings_marker(settings))
    previous = _load_state(settings.sync_state_file)
    sites = load_sites(settings.websites_file)
    web_due = full or is_due(sites, previous)
    if can_skip(previous, fingerprint, full) and not web_due:
        logger.info(f"Drive unchanged since the last run ({len(remote)} files) — database not touched.")
        return 0

    # 2. Something changed (or this is the first run): sync for real.
    store = DocStore(settings.database_url)
    if store.is_sqlite:
        logger.warning("DATABASE_URL is not set, so this sync only fills a local SQLite file. "
                       "That's fine on your own computer; the live server can't see it.")

    embedder = build_embedder(settings)
    vectors = None
    if embedder is not None:
        if store.is_sqlite:
            logger.warning("Meaning search needs Postgres; skipping embeddings.")
            embedder = None
        else:
            vectors = VectorStore(store.engine, embedder.dims, embedder.name)
            vectors.ensure()

    mark_running(store, full)
    try:
        result = sync_from_env(store, full=full, settings=settings, service=service, remote=remote)
        # Drive files become searchable first: reading the websites is slower
        # (some ask for a 10-second pause between pages) and must never hold
        # them up or make the run fail.
        after_sync(store, result.changed or result.failed, vectors, embedder, first_run=True)
        web_state = {k: previous[k] for k in ("web_sites", "web_next") if k in previous}
        if web_due:
            web_state = remember(sites, _read_websites(store, sites, vectors, embedder))
    except Exception as e:
        logger.error(f"Sync failed: {e}")
        return 1
    finally:
        clear_running(store)

    counts = store.counts()
    retry_after = None
    if counts.get(ERROR):
        retry_after = (datetime.now(timezone.utc) + timedelta(hours=ERROR_RETRY_HOURS)).isoformat()
    _save_state(settings.sync_state_file, {"fingerprint": fingerprint, "retry_after": retry_after,
                                           **web_state,
                                           "saved_at": datetime.now(timezone.utc).isoformat()})

    logger.info("=" * 60)
    logger.info(f"Files in Drive:   {result.total_files}")
    logger.info(f"Added:            {result.added}")
    logger.info(f"Updated:          {result.updated}")
    logger.info(f"Renamed/moved:    {result.renamed}")
    logger.info(f"Removed:          {result.removed}")
    logger.info(f"Failed:           {result.failed}")
    logger.info(f"By status:        {counts}")
    logger.info(f"Passages:         {store.chunk_count()}")
    if vectors is not None and vectors.ready:
        logger.info(f"Embeddings:       {vectors.count()}")
    logger.info("=" * 60)
    return 0
