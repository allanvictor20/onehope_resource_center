"""Baseline: the documents and sync_state tables the app has always had.

Databases created before migrations existed already have these tables, so
each one is only created if it is missing. Either way the database ends up
recorded as being at this revision.

Revision ID: 0001_baseline
"""

from alembic import op
import sqlalchemy as sa

revision = "0001_baseline"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    existing = set(sa.inspect(op.get_bind()).get_table_names())
    if "documents" not in existing:
        op.create_table(
            "documents",
            sa.Column("file_id", sa.String(128), primary_key=True),
            sa.Column("name", sa.Text, nullable=False),
            sa.Column("folder", sa.Text, nullable=False),
            sa.Column("drive_url", sa.Text, nullable=False),
            sa.Column("mime_type", sa.String(255), nullable=False),
            sa.Column("modified_time", sa.String(64), nullable=False),
            sa.Column("size_bytes", sa.Integer, nullable=True),
            sa.Column("status", sa.String(32), nullable=False),
            sa.Column("error", sa.Text, nullable=True),
            sa.Column("text", sa.Text, nullable=True),
            sa.Column("synced_at", sa.DateTime(timezone=True), nullable=False),
        )
    if "sync_state" not in existing:
        op.create_table(
            "sync_state",
            sa.Column("key", sa.String(64), primary_key=True),
            sa.Column("value", sa.Text, nullable=True),
        )


def downgrade() -> None:
    op.drop_table("sync_state")
    op.drop_table("documents")
