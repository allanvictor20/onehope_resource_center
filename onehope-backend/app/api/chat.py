"""
app/api/chat.py
───────────────
POST /chat         the whole answer as one JSON object (the original endpoint,
                   unchanged for existing clients)
POST /chat/stream  the same answer sent piece by piece as Server-Sent Events
                   (one HTTP response that delivers the text as it is written)

Both accept an optional conversation_id. Leave it out and nothing is saved
(as before). Send "new" to start a saved conversation, or an id the server
returned earlier to continue one — then the server uses its own copy of the
conversation instead of the history the browser sends.
"""

import json
import logging
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from app.api.deps import check_rate_limit, get_services, user_email
from app.chat import MAX_HISTORY_TURNS, Turn, prepare_turn
from app.llm.prompt import _str_list, extract_json
from app.llm.streaming import AnswerStreamParser
from app.services import Services

logger = logging.getLogger(__name__)
router = APIRouter()

MAX_MESSAGE_CHARS = 2000


class HistoryTurn(BaseModel):
    role: Literal["user", "model", "assistant"]
    content: str = Field(default="", max_length=20000)


class ChatRequest(BaseModel):
    message: str = Field(..., max_length=MAX_MESSAGE_CHARS)
    conversation_history: list[HistoryTurn] = Field(default_factory=list, max_length=60)
    conversation_id: Optional[str] = Field(default=None, max_length=36)


class Source(BaseModel):
    file_name: str
    drive_url: str
    folder: str
    location: Optional[str] = None


class ChatResponse(BaseModel):
    answer: str
    sources: list[Source]
    suggestions: list[str] = []
    needs_clarification: bool = False
    conversation_id: Optional[str] = None
    message_id: Optional[int] = None


# ── shared steps ──────────────────────────────────────────────────────────────

def _start(req: ChatRequest, user: dict, services: Services):
    """Validates the question, loads the conversation and prepares the turn."""
    message = req.message.strip()
    if not message:
        raise HTTPException(status_code=400, detail="Message cannot be empty.")
    email = user_email(user)
    logger.info(f"Question from {email}: {message[:80]}")
    services.check_for_library_changes()
    services.watch_drive()

    conv_id = req.conversation_id if services.chats is not None else None
    if conv_id and conv_id != "new" and services.chats.owns(email, conv_id):
        history = services.chats.history(email, conv_id, MAX_HISTORY_TURNS)
    else:
        if conv_id and conv_id != "new":
            # An id this user doesn't have (an old tab, a chat deleted on
            # another device, a browser-only id): never refuse the question
            # and never touch someone else's conversation — start a new one.
            logger.info("Unknown conversation id; starting a new conversation")
            conv_id = "new"
        history = [t.model_dump() for t in req.conversation_history]

    turn = prepare_turn(message, history, services.library, services.llm)
    return turn, conv_id, email


def _save(services: Services, email: str, conv_id: Optional[str], turn: Turn,
          answer: str, sources: list, suggestions: list):
    """Stores the question and answer when the client asked for it.
    Returns (conversation_id, message_id). Never fails the request."""
    if not conv_id or services.chats is None:
        return None, None
    try:
        if conv_id == "new":
            conv_id = services.chats.create(email, turn.message)
        services.chats.add_message(conv_id, "user", turn.message)
        message_id = services.chats.add_message(conv_id, "assistant", answer, sources, suggestions)
        return conv_id, message_id
    except Exception as e:
        logger.error(f"Could not save the conversation: {e}")
        return (None if conv_id == "new" else conv_id), None


# ── POST /chat ────────────────────────────────────────────────────────────────

@router.post("/chat", response_model=ChatResponse)
def chat(req: ChatRequest, user=Depends(check_rate_limit), services: Services = Depends(get_services)):
    turn, conv_id, email = _start(req, user, services)
    parsed = extract_json(services.llm.complete(turn.model_messages()))

    needs_clarification = bool(parsed.get("needs_clarification", False))
    sources = turn.sources
    if needs_clarification:
        answer = str(parsed.get("clarification_question") or "Could you be a bit more specific?")
        suggestions = _str_list(parsed.get("clarification_options"), 4)
        sources = []
    else:
        answer = str(parsed.get("answer") or "Sorry, I couldn't generate a response. Please try rephrasing.")
        suggestions = _str_list(parsed.get("suggestions"), 3)

    conv_id, message_id = _save(services, email, conv_id, turn, answer, sources, suggestions)
    logger.info(f"Responded. {turn.log_line()} | Clarification: {needs_clarification}")
    return ChatResponse(answer=answer, sources=sources, suggestions=suggestions,
                        needs_clarification=needs_clarification,
                        conversation_id=conv_id, message_id=message_id)


# ── POST /chat/stream ─────────────────────────────────────────────────────────

def _event(name: str, data: dict) -> str:
    return f"event: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@router.post("/chat/stream")
def chat_stream(req: ChatRequest, user=Depends(check_rate_limit), services: Services = Depends(get_services)):
    turn, conv_id, email = _start(req, user, services)
    services.llm.client()          # fail now (a normal HTTP error) if the AI isn't configured

    def events():
        yield _event("meta", {"sources": turn.sources})
        parser = AnswerStreamParser()
        try:
            for piece in services.llm.stream(turn.model_messages(streaming=True)):
                text = parser.feed(piece)
                if text:
                    yield _event("delta", {"text": text})
        except HTTPException as e:
            yield _event("error", {"detail": e.detail})
            return
        except Exception as e:
            logger.error(f"Streaming failed: {e}")
            yield _event("error", {"detail": "The answer was cut short. Please try again."})
            return

        result = parser.finish()
        sources = [] if result["needs_clarification"] else turn.sources
        saved_id, message_id = _save(services, email, conv_id, turn, result["answer"],
                                     sources, result["suggestions"])
        logger.info(f"Streamed. {turn.log_line()} | Clarification: {result['needs_clarification']}")
        yield _event("done", {**result, "sources": sources,
                              "conversation_id": saved_id, "message_id": message_id})

    return StreamingResponse(events(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
