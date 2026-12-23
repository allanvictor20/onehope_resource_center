"""
app/chat.py
───────────
What happens between a question arriving and the model being called — shared
by POST /chat (one JSON answer) and POST /chat/stream (answer word by word):

  1. Work out what to search for. A short follow-up ("tell me more") is
     rewritten into a full question by a small model, or — if that isn't
     available — joined with the previous question.
  2. Search the passages and the catalogue; for "what films do we have?"
     list every file of that type.
  3. Choose the source links shown under the answer.
  4. Build the messages for the model: system prompt with the retrieved
     material, recent conversation, and the question.
"""

import logging
from dataclasses import dataclass, field
from typing import Optional

from app.core.kinds import MAX_LISTED, _KIND_WORDS, requested_kind, requested_languages
from app.search.catalog import _strip_generic
from app.core.text import display_name, doc_key
from app.llm.prompt import SYSTEM_PROMPT, STREAM_SYSTEM_PROMPT, build_context_block
from app.search.context import build_context
from app.search.focus import FOCUS_CONTEXT_CHARS, FOCUS_PASSAGES, is_overview, named_document
from app.search.ranking import TOP_K_CHUNKS
from app.search.websites import prefers_websites, websites_first
from app.drive.reader import extract_file_id
from app.web.common import read_on

logger = logging.getLogger(__name__)

MAX_SOURCES = 6
MAX_HISTORY_TURNS = 10
MAX_HISTORY_CHARS = 1500
SHORT_FOLLOW_UP_WORDS = 4
LANGUAGE_SOURCES_WITH_OTHER_WORDS = 3


@dataclass
class Turn:
    message: str
    search_query: str
    sources: list
    used_chunks: list
    catalog_hits: list
    listed: list
    kind: Optional[str]
    history: list = field(default_factory=list)
    context_block: str = ""
    # Why each source was chosen ("list", "language", "title", "passage") —
    # for the search evaluation report; not sent to the browser.
    source_origins: list = field(default_factory=list)
    # The one file the question is about, when it names one (app/search/focus.py)
    focus: Optional[str] = None

    def model_messages(self, streaming: bool = False) -> list:
        template = STREAM_SYSTEM_PROMPT if streaming else SYSTEM_PROMPT
        messages = [{"role": "system", "content": template.format(context_block=self.context_block)}]
        for turn in self.history[-MAX_HISTORY_TURNS:]:
            content = (turn.get("content") or "")
            if content.strip():
                messages.append({
                    "role": "assistant" if turn.get("role") in ("model", "assistant") else "user",
                    "content": content[:MAX_HISTORY_CHARS],
                })
        messages.append({"role": "user", "content": self.message})
        return messages

    def log_line(self) -> str:
        return (f"Chunks: {len(self.used_chunks)} | Catalogue: {len(self.catalog_hits)} | "
                f"Listed {self.kind or '-'}: {len(self.listed)} | Sources: {len(self.sources)}")


def search_query_for(message: str, history: list, llm) -> str:
    """What to search for. Long questions stand on their own; short
    follow-ups need the conversation to make sense."""
    if len(message.split()) > SHORT_FOLLOW_UP_WORDS or not history:
        return message
    rewritten = llm.rewrite(history, message) if llm is not None else None
    if rewritten:
        logger.info(f"Follow-up rewritten for search: {rewritten[:80]}")
        return rewritten
    prev_user = next((t.get("content", "") for t in reversed(history) if t.get("role") == "user"), "")
    return f"{prev_user} {message}".strip()


def _with_date(passage: dict, checked: dict) -> dict:
    """A website passage says when the site was last read: "read 23 Dec 2026"."""
    when = read_on(checked, passage.get("folder"))
    if not when:
        return passage
    return {**passage, "location": ", ".join(x for x in (passage.get("location"), when) if x)}


def prepare_turn(message: str, history: list, library, llm=None) -> Turn:
    search_query = search_query_for(message, history, llm)
    catalog = library.get_catalog()

    # "Take me through the Stewarding AI ET slides": give the AI much more of
    # that one file (in its own order) instead of 2 passages among 6.
    focus_entry = named_document(search_query, catalog.entries)
    results, focus = [], None
    if focus_entry:
        file_id = extract_file_id(focus_entry.get("drive_url", ""))
        if file_id:
            results = library.document_passages(file_id, search_query, FOCUS_PASSAGES,
                                                is_overview(search_query, focus_entry))
        if results:
            focus = display_name(focus_entry["file_name"])
            logger.info(f"Question names one file — using {len(results)} passages from it: {focus}")
    if results:
        doc_context, used_chunks = build_context(results, max_chars=FOCUS_CONTEXT_CHARS)
    else:
        results = library.search(search_query)
        if library.has_websites and prefers_websites(search_query):
            results = websites_first(library.search(search_query, websites=True), results, TOP_K_CHUNKS)
            logger.info("Question about something that changes — websites first")
        results = [_with_date(r, library.websites_checked) for r in results]
        doc_context, used_chunks = build_context(results)

    # "What films do we have?" — list that type of file directly, since the
    # titles rarely contain the word the user asked with.
    kind = requested_kind(search_query)
    listed = catalog.list_kind(kind, search_query) if kind else []
    listed_keys = {doc_key(e["file_name"]) for e in listed}

    # "What do we have in Luganda?" — files whose title names the language come
    # before passages that merely mention Uganda. A question that is only about
    # the language gets up to a full set of them; otherwise a few, leaving room
    # for passages that answer the rest of the question.
    languages = requested_languages(search_query)
    in_language = []
    if languages:
        other_words = [w for w in _strip_generic(search_query).split()
                       if w not in languages and w not in _KIND_WORDS]
        limit = MAX_SOURCES if not other_words else LANGUAGE_SOURCES_WITH_OTHER_WORDS
        in_language = [e for e in catalog.by_language(languages, search_query, top_k=limit)
                       if doc_key(e["file_name"]) not in listed_keys]
    language_keys = {doc_key(e["file_name"]) for e in in_language}
    catalog_hits = in_language + [e for e in catalog.search(search_query)
                                  if doc_key(e["file_name"]) not in listed_keys | language_keys]

    # Sources: the listed files first (they are the answer), then files in the
    # language asked about, then documents the model actually saw, then other
    # catalogue matches. When a type was listed, only those files are shown, so
    # documents that merely mention "OneHope" don't crowd the links.
    max_sources = min(len(listed), MAX_LISTED) if listed else MAX_SOURCES
    sources, seen = [], set()
    origins = []
    tagged = ([(e, "list") for e in listed] + [(e, "language") for e in in_language]
              + [(c, "passage") for c in used_chunks] + [(e, "title") for e in catalog_hits])
    for item, origin in tagged:
        key = doc_key(item["file_name"])
        url = item.get("drive_url", "")
        if not url or key in seen or len(sources) >= max_sources:
            continue
        seen.add(key)
        origins.append(origin)
        source = {"file_name": display_name(item["file_name"]), "drive_url": url,
                  "folder": item.get("folder") or "General"}
        if item.get("location"):
            source["location"] = item["location"]
        sources.append(source)

    return Turn(
        message=message, search_query=search_query, sources=sources, used_chunks=used_chunks,
        catalog_hits=catalog_hits, listed=listed, kind=kind, history=list(history),
        context_block=build_context_block(doc_context, catalog_hits, listed, kind),
        source_origins=origins, focus=focus,
    )
