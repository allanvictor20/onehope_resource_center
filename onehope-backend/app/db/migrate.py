"""
app/db/migrate.py
─────────────────
Brings a database's tables up to date by running the Alembic migrations in
migrations/versions/. Called automatically whenever the app or the sync
worker opens the database, so nobody has to run anything by hand.

Alembic (a database migration tool) records which migrations a database has
had in a small table called alembic_version, so each one runs only once.
"""

from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.engine import Engine

from app.config import BACKEND_DIR

MIGRATIONS_DIR = BACKEND_DIR / "migrations"
_LOCK_ID = 7243610      # any fixed number; stops two processes migrating at once


def alembic_config() -> Config:
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    return cfg


def upgrade_database(engine: Engine) -> None:
    cfg = alembic_config()
    with engine.begin() as conn:
        if conn.dialect.name == "postgresql":
            # The web server and the sync worker may start together; the
            # second one waits here until the first has finished migrating.
            conn.execute(text(f"SELECT pg_advisory_xact_lock({_LOCK_ID})"))
        cfg.attributes["connection"] = conn
        command.upgrade(cfg, "head")
