"""Alembic environment: runs migrations on the connection app/db/migrate.py
passes in, or on DATABASE_URL when run from the command line
(cd onehope-backend && alembic -c migrations/alembic.ini upgrade head)."""

from alembic import context
from sqlalchemy import create_engine

config = context.config


def run() -> None:
    connection = config.attributes.get("connection")
    if connection is not None:
        context.configure(connection=connection, target_metadata=None)
        with context.begin_transaction():
            context.run_migrations()
        return

    from app.config import get_settings
    from app.db.store import normalise_database_url
    engine = create_engine(normalise_database_url(get_settings().database_url))
    with engine.begin() as conn:
        context.configure(connection=conn, target_metadata=None)
        with context.begin_transaction():
            context.run_migrations()


run()
