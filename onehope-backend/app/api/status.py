"""
app/api/status.py
─────────────────
GET /             public health check (never touches the database, because
                  an uptime pinger calls it every few minutes)
GET /me           who is signed in, and whether they're an administrator
GET /index-status library details for the admin view
POST /reindex     sync with Drive now (administrators only)
"""

import logging
import threading

from fastapi import APIRouter, Depends, HTTPException

from app.api.deps import get_services, is_admin, require_admin, verify_google_token
from app.memutil import rss_mb
from app.services import Services
from app.sync.dispatch import start_workflow
from app.sync.steps import running_info

logger = logging.getLogger(__name__)
router = APIRouter()


@router.get("/")
def health_check(services: Services = Depends(get_services)):
    library, sync = services.library, services.sync
    last = sync.last_sync() or {}
    return {
        "status": "ok",
        "docs_indexed": library.num_docs,
        "chunks_indexed": library.num_chunks,
        "files_in_library": len(library.doc_meta),
        "search_ready": library.ready,
        "syncing": sync.progress["running"],
        "last_sync": last.get("finished_at"),
        "auth_enabled": not services.settings.auth_disabled,
    }


@router.get("/me")
def me(user=Depends(verify_google_token), services: Services = Depends(get_services)):
    services.watch_drive()      # opening the app is a good moment to look for new Drive files
    admin = is_admin(user, services)
    s = services.settings
    # The "Sync from Drive" button only shows when pressing it can work.
    can_sync = admin and bool(s.sync_source) and (s.sync_mode == "inline" or s.github_dispatch_configured)
    return {"email": (user.get("email") or "").lower(), "is_admin": admin, "can_sync": can_sync,
            "history_on_server": services.chats is not None}


@router.get("/index-status")
def index_status(user=Depends(verify_google_token), services: Services = Depends(get_services)):
    settings, store, library = services.settings, services.store, services.library
    running = services.sync.progress["running"]
    if settings.sync_mode == "external":
        running = running_info(store) is not None
        services.sync.reload_last_sync()
    body = {
        "indexed": library.ready,
        "total_chunks": library.num_chunks,
        "total_docs": library.num_docs,
        "memory_mb": rss_mb(),
        "files_in_library": len(library.doc_meta),
        "files_by_status": store.counts(),
        "in_progress": running,
        "source": settings.sync_source,
        "storage": "sqlite" if store.is_sqlite else "postgres",
        "search": library.mode,
        "meaning_search": library.meaning_search_on,
        "sync_mode": settings.sync_mode,
        "sync_interval_minutes": settings.sync_interval_minutes,
        "last_sync": services.sync.last_sync(),
    }
    if services.vectors is not None and services.vectors.ready:
        body["embedded_passages"] = services.vectors.count()
    if services.chats is not None:
        body["feedback"] = services.chats.feedback_summary()
    return body


@router.post("/reindex")
def trigger_sync(full: bool = False, user=Depends(require_admin), services: Services = Depends(get_services)):
    """Syncs with Drive now instead of waiting for the next scheduled run.
    ?full=true re-reads every file (only needed after changing extraction code)."""
    settings = services.settings
    if not settings.sync_source:
        raise HTTPException(status_code=503, detail="Drive sync is not configured on the server.")
    logger.info(f"Manual {'full ' if full else ''}sync requested by {user.get('email')}")

    if settings.sync_mode == "external":
        ok, message = start_workflow(settings, full)
        if not ok:
            raise HTTPException(status_code=503, detail=message)
        return {"status": "sync_started", "message": message}

    if services.sync.progress["running"]:
        return {"status": "already_running", "message": "A sync is already in progress."}
    threading.Thread(target=services.sync.run, kwargs={"full": full}, daemon=True).start()
    return {"status": "sync_started", "message": "Sync started. Poll /index-status for progress."}
