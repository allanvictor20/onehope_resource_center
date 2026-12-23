"""
app/search/focus.py
───────────────────
Questions about one particular file ("take me through the Stewarding AI ET
slides", "what does the Mentorship Manual say about meetings?").

Normally each question gets the 6 best passages from the whole library, at
most 2 from any one document, so a long manual can't crowd out everything
else. That is right for general questions but far too little when someone
asks about a single file. When the question names a file, the AI instead gets
up to FOCUS_PASSAGES passages from that file, in the file's own order:
  • for "take me through it" / "summarise it" — the opening passages;
  • for a specific question about it — the passages that match best.

A question "names" a file when nearly all the distinctive words of its title
appear in the question (at least two of them), and no other document matches
equally well. Generic title words (file types, months, years, "final",
"copy" …) don't count.
"""

import re
from typing import Optional

from app.web.common import WEB_FOLDER
from app.core.text import _EXTENSION_RE, display_name, doc_key, searchable_title

FOCUS_PASSAGES = 8
FOCUS_CONTEXT_CHARS = 15_000     # room for 8 passages of ~300 words
_MIN_TITLE_SHARE = 0.75

_IGNORED_TITLE_WORDS = {
    "pdf", "ppt", "pptx", "doc", "docx", "xls", "xlsx", "csv", "txt", "copy", "final", "draft", "updated",
    "new", "version", "v1", "v2", "v3", "read", "only", "autosaved", "the", "of", "and", "for", "a", "an",
    "to", "in", "on", "with", "your", "our", "by", "at", "from",
    # question words that happen to start some titles ("02_What is 1for50")
    "what", "is", "are", "how", "why", "who", "where", "when", "which", "do", "does", "can", "it", "this",
    "that", "you", "we", "my", "me", "about",
    "jan", "january", "feb", "february", "mar", "march", "apr", "april", "may", "jun", "june", "jul",
    "july", "aug", "august", "sep", "sept", "september", "oct", "october", "nov", "november", "dec",
    "december",
}

# Words that ask about a file as a whole rather than about something in it.
_OVERVIEW_WORDS = {
    "take", "me", "through", "walk", "summarise", "summarize", "summary", "overview", "outline", "explain",
    "talk", "talks", "about", "cover", "covers", "covered", "contents", "content", "say", "says", "said",
    "what", "whats", "does", "do", "did", "is", "are", "it", "its", "them", "they", "this", "that", "these",
    "those", "the", "a", "an", "of", "in", "on", "please", "tell", "give", "can", "you", "could", "would",
    "key", "main", "points", "point", "ideas", "idea", "topics", "topic", "inside", "all", "whole",
    "slides", "slide", "deck", "presentation", "document", "doc", "file", "pdf", "manual", "guide",
    "book", "workbook", "booklet", "and", "for", "to", "be", "there", "here", "how", "go", "over",
    "describe", "breakdown", "break", "down", "detail", "details", "more", "everything", "whole", "entire",
}


def _words(text: str) -> list:
    return re.findall(r"[a-z0-9]+", (text or "").lower())


def _distinctive(words: list) -> list:
    out = []
    for w in words:
        if len(w) >= 2 and not w.isdigit() and w not in _IGNORED_TITLE_WORDS and w not in out:
            out.append(w)
    return out


def _title_variants(file_name: str) -> list:
    """The title's distinctive words as written ("OneHope Africa Manual" →
    onehope, africa, manual) and with run-together words split
    ("CatalyzeExpressionVDS" → catalyze, expression, vds)."""
    base = _EXTENSION_RE.sub("", display_name(file_name)).strip()
    full = searchable_title(file_name)
    split = full[:-len(base)].strip() if full.lower().endswith(base.lower()) and full.lower() != base.lower() else full
    variants = [_distinctive(_words(base))]
    if _distinctive(_words(split)) != variants[0]:
        variants.append(_distinctive(_words(split)))
    return variants


def title_words(file_name: str) -> list:
    """The distinctive words of a title, in order, without repeats."""
    return _title_variants(file_name)[0]


def named_document(query: str, entries: list) -> Optional[dict]:
    """The catalogue entry for the one readable file the question names, if any."""
    asked = set(_words(query))
    candidates = []
    for e in entries:
        if WEB_FOLDER in (e.get("folder") or ""):
            continue        # "Affect Destiny … in Uganda" is a topic, not the document of that name
        if e.get("unread") or e.get("kind") in ("video", "audio", "image"):
            continue        # nothing to read in it
        best_fit = None
        for words in _title_variants(e.get("file_name", "")):
            if len(words) < 2:
                continue    # a one-word title is a topic, not a file reference
            matched = sum(1 for w in words if w in asked)
            fit = (matched / len(words), matched)
            if matched >= 2 and fit[0] >= _MIN_TITLE_SHARE and (best_fit is None or fit > best_fit):
                best_fit = fit
        if best_fit:
            candidates.append((best_fit[0], best_fit[1], e))
    if not candidates:
        return None
    candidates.sort(key=lambda c: (-c[0], -c[1]))
    best_share, best_matched, best = candidates[0]
    for share, matched, e in candidates[1:]:
        if (share, matched) == (best_share, best_matched) and doc_key(e["file_name"]) != doc_key(best["file_name"]):
            return None     # two different files fit equally well: don't guess
    return best


def is_overview(query: str, entry: dict) -> bool:
    """True when the question asks about the file as a whole ("take me
    through it"), not about one thing in it."""
    title = set(title_words(entry.get("file_name", ""))) | set(_words(searchable_title(entry.get("file_name", ""))))
    rest = [w for w in _words(query) if w not in title and w not in _OVERVIEW_WORDS and not w.isdigit()]
    return not rest
