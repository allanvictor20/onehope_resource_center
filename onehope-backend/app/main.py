"""
app/main.py
───────────
Builds the FastAPI application. Render starts it with `uvicorn main:app`
(main.py at the top of onehope-backend just imports `app` from here).

At start-up (the "lifespan"):
  1. connect to the database (migrating it if needed) and load the library;
  2. SYNC_MODE=inline  → schedule a Drive sync now and every SYNC_INTERVAL_MINUTES;
     SYNC_MODE=external → nothing to schedule: the GitHub workflow syncs, and
     the server notices changes on the next question;
  3. EMBEDDINGS=local  → load the embedding model in the background.
"""

from app import memutil

memutil.tune_malloc()          # before anything big is allocated

import logging                                              # noqa: E402
from contextlib import asynccontextmanager                  # noqa: E402
from datetime import datetime, timezone                     # noqa: E402
from typing import Optional                                 # noqa: E402

from apscheduler.schedulers.background import BackgroundScheduler  # noqa: E402
from fastapi import FastAPI                                 # noqa: E402
from fastapi.middleware.cors import CORSMiddleware          # noqa: E402

from app.api import chat, conversations, status             # noqa: E402
from app.config import Settings, get_settings               # noqa: E402
from app.services import Services, build_services           # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("app")


def _startup_warnings(settings: Settings, services: Services) -> None:
    if settings.auth_disabled:
        logger.warning("⚠️  AUTH_DISABLED=true — the API is open to anyone. Never use this in production.")
    elif not settings.google_client_id:
        logger.error("GOOGLE_CLIENT_ID is not set: /chat will refuse all requests until it is.")
    if not settings.admin_emails and not settings.auth_disabled:
        logger.warning("ADMIN_EMAILS is empty: nobody can trigger a manual sync.")
    if services.store.is_sqlite:
        logger.warning("DATABASE_URL is not set — using a local SQLite file. On Render's free tier this "
                       "is wiped on restart and every document is re-read from Drive. Set DATABASE_URL "
                       "to a free Neon Postgres to keep it.")
        if settings.sync_mode == "external":
            logger.error("SYNC_MODE=external needs DATABASE_URL: the sync worker can't reach a local "
                         "SQLite file. Nothing will sync until DATABASE_URL is set.")


def create_app(settings: Optional[Settings] = None, services: Optional[Services] = None) -> FastAPI:
    settings = settings or (services.settings if services else get_settings())

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        logger.info("Starting OneHope Resource Centre backend...")
        if app.state.services is None:
            app.state.services = build_services(settings)
        svc: Services = app.state.services
        _startup_warnings(settings, svc)

        svc.library.refresh()          # serve what we already have straight away
        svc.library.get_catalog()

        scheduler = BackgroundScheduler()
        if settings.sync_mode == "inline" and settings.sync_source:
            # First run happens immediately, then every SYNC_INTERVAL_MINUTES.
            scheduler.add_job(svc.sync.run, trigger="interval", minutes=settings.sync_interval_minutes,
                              next_run_time=datetime.now(timezone.utc), id="drive_sync",
                              max_instances=1, coalesce=True, replace_existing=True)
            logger.info(f"Drive sync ({settings.sync_source}) every {settings.sync_interval_minutes} minutes.")
        elif settings.sync_mode == "external":
            logger.info("SYNC_MODE=external: the GitHub workflow syncs Drive; this server only reads.")
        else:
            logger.warning("No DRIVE_FOLDER_ID or SHEET_CSV_URL set — documents will not sync.")
        scheduler.start()
        if svc.embedder is not None:
            svc.embedder.warm_up()
        logger.info("Backend ready.")
        yield
        scheduler.shutdown(wait=False)
        logger.info("Backend shutting down.")

    app = FastAPI(title="OneHope Resource Centre API", version="4.0.0", lifespan=lifespan)
    app.state.services = services

    # Auth uses a bearer token, not cookies, so credentials are never needed.
    # Set ALLOWED_ORIGINS to the frontend's URL(s) in production.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.allowed_origins or ["*"],
        allow_credentials=False,
        allow_methods=["GET", "POST", "DELETE"],
        allow_headers=["Authorization", "Content-Type"],
    )
    app.include_router(status.router)
    app.include_router(chat.router)
    app.include_router(conversations.router)
    return app


app = create_app()
