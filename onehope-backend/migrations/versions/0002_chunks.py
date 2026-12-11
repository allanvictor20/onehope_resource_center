"""Passages table for search.

Every searchable document is split into ~300-word passages, each knowing the
pages or slides it came from. On Postgres a generated search column (tsv) is
added: Postgres keeps it up to date by itself and searches it through a GIN
index (generalised inverted index, the index type built for full-text search).
Title words get weight A and passage words weight B, so a question that names
a resource finds it first.

Existing documents get their passages from the next sync (the worker backfills
any searchable document that has none).

Revision ID: 0002_chunks
"""

from alembic import op
import sqlalchemy as sa

revision = "0002_chunks"
down_revision = "0001_baseline"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "chunks",
        sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
        sa.Column("file_id", sa.String(128),
                  sa.ForeignKey("documents.file_id", ondelete="CASCADE"), nullable=False),
        sa.Column("ordinal", sa.Integer, nullable=False),
        sa.Column("title", sa.Text, nullable=False, server_default=""),
        sa.Column("location", sa.Text, nullable=True),
        sa.Column("text", sa.Text, nullable=False),
    )
    op.create_index("ix_chunks_file_id", "chunks", ["file_id"])

    if op.get_bind().dialect.name == "postgresql":
        op.execute("""
            ALTER TABLE chunks ADD COLUMN tsv tsvector GENERATED ALWAYS AS (
                setweight(to_tsvector('english', coalesce(title, '')), 'A') ||
                setweight(to_tsvector('english', text), 'B')
            ) STORED
        """)
        op.execute("CREATE INDEX ix_chunks_tsv ON chunks USING GIN (tsv)")


def downgrade() -> None:
    op.drop_table("chunks")
