"""
app/db/schema.py
────────────────
The database tables, described once with SQLAlchemy. The migrations in
migrations/versions/ create and change them; this file is what the code reads
and writes through.

  documents      one row per Drive file: metadata + its full extracted text
  sync_state     small key/value settings the sync keeps (last result, …)
  chunks         the ~300-word passages search runs over, with page/slide
  conversations  saved chats, one row per conversation
  messages       the questions and answers in each conversation, with feedback

Postgres also gets a search column on chunks (tsv) that SQLite doesn't have;
it is added by migration 0002 and filled in by Postgres automatically.
"""

from sqlalchemy import Column, DateTime, ForeignKey, Integer, MetaData, String, Table, Text

metadata = MetaData()

documents = Table(
    "documents", metadata,
    Column("file_id", String(128), primary_key=True),
    Column("name", Text, nullable=False),
    Column("folder", Text, nullable=False, default="General"),
    Column("drive_url", Text, nullable=False),
    Column("mime_type", String(255), nullable=False, default=""),
    Column("modified_time", String(64), nullable=False, default=""),
    Column("size_bytes", Integer, nullable=True),
    Column("status", String(32), nullable=False),
    Column("error", Text, nullable=True),
    Column("text", Text, nullable=True),
    Column("synced_at", DateTime(timezone=True), nullable=False),
)

sync_state = Table(
    "sync_state", metadata,
    Column("key", String(64), primary_key=True),
    Column("value", Text, nullable=True),
)

chunks = Table(
    "chunks", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("file_id", String(128), ForeignKey("documents.file_id", ondelete="CASCADE"),
           nullable=False, index=True),
    Column("ordinal", Integer, nullable=False),
    Column("title", Text, nullable=False, default=""),
    Column("location", Text, nullable=True),
    Column("text", Text, nullable=False),
)

conversations = Table(
    "conversations", metadata,
    Column("id", String(36), primary_key=True),
    Column("user_email", String(320), nullable=False, index=True),
    Column("title", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("updated_at", DateTime(timezone=True), nullable=False, index=True),
)

messages = Table(
    "messages", metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column("conversation_id", String(36), ForeignKey("conversations.id", ondelete="CASCADE"),
           nullable=False, index=True),
    Column("role", String(16), nullable=False),          # "user" or "assistant"
    Column("content", Text, nullable=False),
    Column("sources", Text, nullable=True),               # JSON list
    Column("suggestions", Text, nullable=True),           # JSON list
    Column("rating", Integer, nullable=True),             # 1 = helpful, -1 = not helpful
    Column("feedback_note", Text, nullable=True),
    Column("created_at", DateTime(timezone=True), nullable=False),
)
