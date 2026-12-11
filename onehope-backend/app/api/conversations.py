"""
app/api/conversations.py
────────────────────────
Saved chat history and feedback, always limited to the signed-in user.

GET    /conversations                 the user's recent conversations
GET    /conversations/{id}            one conversation with its messages
DELETE /conversations/{id}
POST   /conversations/import          copy chats saved in the browser
POST   /messages/{id}/feedback        thumbs up (1) or down (-1) on an answer
"""

from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.api.deps import get_services, user_email, verify_google_token
from app.services import Services

router = APIRouter()


class ImportedMessage(BaseModel):
    role: Literal["user", "assistant", "ai", "model"]
    content: str = Field(default="", max_length=20000)
    sources: Optional[list] = Field(default=None, max_length=20)


class ImportedChat(BaseModel):
    title: str = Field(default="", max_length=200)
    messages: list[ImportedMessage] = Field(default_factory=list, max_length=200)


class ImportRequest(BaseModel):
    chats: list[ImportedChat] = Field(default_factory=list, max_length=50)


class Feedback(BaseModel):
    rating: Literal[1, -1]
    note: str = Field(default="", max_length=1000)


def _chats(services: Services):
    if services.chats is None:
        raise HTTPException(status_code=404, detail="Conversation history is not stored on this server.")
    return services.chats


@router.get("/conversations")
def list_conversations(user=Depends(verify_google_token), services: Services = Depends(get_services)):
    if services.chats is None:
        return {"enabled": False, "conversations": []}
    return {"enabled": True, "conversations": services.chats.list_for(user_email(user))}


@router.get("/conversations/{conv_id}")
def get_conversation(conv_id: str, user=Depends(verify_google_token), services: Services = Depends(get_services)):
    conv = _chats(services).get(user_email(user), conv_id)
    if conv is None:
        raise HTTPException(status_code=404, detail="Conversation not found.")
    return conv


@router.delete("/conversations/{conv_id}")
def delete_conversation(conv_id: str, user=Depends(verify_google_token), services: Services = Depends(get_services)):
    if not _chats(services).delete(user_email(user), conv_id):
        raise HTTPException(status_code=404, detail="Conversation not found.")
    return {"deleted": True}


@router.post("/conversations/import")
def import_conversations(req: ImportRequest, user=Depends(verify_google_token),
                         services: Services = Depends(get_services)):
    chats = []
    for chat in req.chats:
        msgs = [{"role": "assistant" if m.role in ("ai", "model", "assistant") else "user",
                 "content": m.content, "sources": m.sources} for m in chat.messages]
        chats.append({"title": chat.title, "messages": msgs})
    return {"imported": _chats(services).import_local(user_email(user), chats)}


@router.post("/messages/{message_id}/feedback")
def give_feedback(message_id: int, body: Feedback, user=Depends(verify_google_token),
                  services: Services = Depends(get_services)):
    if not _chats(services).rate(user_email(user), message_id, body.rating, body.note):
        raise HTTPException(status_code=404, detail="Answer not found.")
    return {"saved": True}
