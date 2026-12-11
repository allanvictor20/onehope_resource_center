"""
app/db/chats.py
───────────────
Saved conversations and the feedback people give on answers.

Every read and write is scoped to the signed-in user's email address, so
nobody can open, rate or delete someone else's conversation, even by guessing
its id.
"""

import json
import uuid
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.engine import Engine

from app.db.schema import conversations, messages

MAX_TITLE_CHARS = 80
MAX_CONVERSATIONS_LISTED = 50
MAX_IMPORT_CONVERSATIONS = 20
MAX_IMPORT_MESSAGES = 60
MAX_STORED_MESSAGE_CHARS = 20000


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value) -> Optional[str]:
    if value is None:
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.isoformat()


def _title_from(text: str) -> str:
    text = " ".join((text or "").split())
    return (text[:40] + "…") if len(text) > 40 else (text or "New conversation")


def _json_list(value) -> Optional[str]:
    return json.dumps(value) if value else None


def _load_list(value) -> list:
    try:
        loaded = json.loads(value) if value else []
        return loaded if isinstance(loaded, list) else []
    except ValueError:
        return []


class ChatStore:
    def __init__(self, engine: Engine):
        self.engine = engine

    # ── conversations ─────────────────────────────────────────────────────────

    def create(self, user: str, first_message: str, title: Optional[str] = None) -> str:
        conv_id = str(uuid.uuid4())
        now = _now()
        with self.engine.begin() as conn:
            conn.execute(insert(conversations).values(
                id=conv_id, user_email=user,
                title=(title or _title_from(first_message))[:MAX_TITLE_CHARS],
                created_at=now, updated_at=now))
        return conv_id

    def owns(self, user: str, conv_id: str) -> bool:
        with self.engine.connect() as conn:
            return conn.execute(select(conversations.c.id).where(
                conversations.c.id == conv_id, conversations.c.user_email == user)).first() is not None

    def list_for(self, user: str, limit: int = MAX_CONVERSATIONS_LISTED) -> list:
        with self.engine.connect() as conn:
            rows = conn.execute(
                select(conversations.c.id, conversations.c.title, conversations.c.updated_at)
                .where(conversations.c.user_email == user)
                .order_by(conversations.c.updated_at.desc()).limit(limit))
            return [{"id": r.id, "title": r.title, "updated_at": _iso(r.updated_at)} for r in rows]

    def get(self, user: str, conv_id: str) -> Optional[dict]:
        with self.engine.connect() as conn:
            conv = conn.execute(select(conversations).where(
                conversations.c.id == conv_id, conversations.c.user_email == user)).first()
            if conv is None:
                return None
            rows = conn.execute(select(messages).where(messages.c.conversation_id == conv_id)
                                .order_by(messages.c.id)).all()
        return {
            "id": conv.id, "title": conv.title, "updated_at": _iso(conv.updated_at),
            "messages": [{
                "id": m.id, "role": m.role, "content": m.content,
                "sources": _load_list(m.sources), "suggestions": _load_list(m.suggestions),
                "rating": m.rating,
            } for m in rows],
        }

    def history(self, user: str, conv_id: str, limit: int) -> list:
        """The last `limit` turns as {role, content}, oldest first, for the model."""
        with self.engine.connect() as conn:
            rows = conn.execute(
                select(messages.c.role, messages.c.content)
                .join(conversations, conversations.c.id == messages.c.conversation_id)
                .where(messages.c.conversation_id == conv_id, conversations.c.user_email == user)
                .order_by(messages.c.id.desc()).limit(limit)).all()
        return [{"role": r.role, "content": r.content} for r in reversed(rows)]

    def delete(self, user: str, conv_id: str) -> bool:
        if not self.owns(user, conv_id):
            return False
        with self.engine.begin() as conn:
            conn.execute(delete(messages).where(messages.c.conversation_id == conv_id))
            conn.execute(delete(conversations).where(conversations.c.id == conv_id))
        return True

    # ── messages ──────────────────────────────────────────────────────────────

    def add_message(self, conv_id: str, role: str, content: str,
                    sources: Optional[list] = None, suggestions: Optional[list] = None) -> int:
        now = _now()
        with self.engine.begin() as conn:
            result = conn.execute(insert(messages).values(
                conversation_id=conv_id, role=role, content=(content or "")[:MAX_STORED_MESSAGE_CHARS],
                sources=_json_list(sources), suggestions=_json_list(suggestions), created_at=now))
            conn.execute(update(conversations).where(conversations.c.id == conv_id).values(updated_at=now))
            return int(result.inserted_primary_key[0])

    def rate(self, user: str, message_id: int, rating: int, note: str = "") -> bool:
        """Records 1 (helpful) or -1 (not helpful) on one of the user's answers."""
        owned = (select(messages.c.id)
                 .join(conversations, conversations.c.id == messages.c.conversation_id)
                 .where(messages.c.id == message_id, messages.c.role == "assistant",
                        conversations.c.user_email == user))
        with self.engine.begin() as conn:
            if conn.execute(owned).first() is None:
                return False
            conn.execute(update(messages).where(messages.c.id == message_id)
                         .values(rating=rating, feedback_note=(note or "")[:1000] or None))
        return True

    def import_local(self, user: str, chats: list) -> int:
        """Copies conversations saved in the browser (before history moved to
        the server) into the database. Returns how many were imported."""
        imported = 0
        already = self._existing_keys(user)
        for chat in chats[:MAX_IMPORT_CONVERSATIONS]:
            msgs = [m for m in chat.get("messages", [])[:MAX_IMPORT_MESSAGES]
                    if m.get("role") in ("user", "assistant") and (m.get("content") or "").strip()]
            if not msgs:
                continue
            title = (chat.get("title") or _title_from(msgs[0]["content"]))[:MAX_TITLE_CHARS]
            key = (title, msgs[0]["content"][:MAX_STORED_MESSAGE_CHARS])
            if key in already:          # imported before (e.g. from another tab)
                continue
            already.add(key)
            conv_id = self.create(user, msgs[0]["content"], title=title)
            for m in msgs:
                self.add_message(conv_id, m["role"], m["content"], sources=m.get("sources") or None)
            imported += 1
        return imported

    def _existing_keys(self, user: str) -> set:
        """(title, first message) of the user's conversations, to skip repeats."""
        first_id = (select(func.min(messages.c.id)).where(messages.c.conversation_id == conversations.c.id)
                    .correlate(conversations).scalar_subquery())
        with self.engine.connect() as conn:
            rows = conn.execute(
                select(conversations.c.title, messages.c.content)
                .join(messages, messages.c.id == first_id)
                .where(conversations.c.user_email == user))
            return {(r.title, r.content) for r in rows}

    def feedback_summary(self) -> dict:
        """Counts of helpful / not helpful answers, for the admin status page."""
        with self.engine.connect() as conn:
            rows = conn.execute(select(messages.c.rating, func.count())
                                .where(messages.c.rating.is_not(None)).group_by(messages.c.rating))
            counts = {r[0]: r[1] for r in rows}
        return {"helpful": counts.get(1, 0), "not_helpful": counts.get(-1, 0)}
