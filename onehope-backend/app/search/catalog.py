"""
app/search/catalog.py
─────────────────────
Title-level search over every file in the library, including videos and
images that have no text. Small (titles only), so it always lives in memory.
"""

import math
from collections import Counter

from app.core.kinds import (MAX_LISTED, _GENERIC_QUERY_WORDS, _KIND_WORDS, folder_matches_kind, kind_of,
                            names_language)
from app.core.text import display_name, doc_key, is_junk_file, searchable_title
from app.search.tokens import _strip_accents, tokenize

CATALOG_MATCHES = 8


def _strip_generic(query: str, drop_kind_words: bool = False) -> str:
    drop = _GENERIC_QUERY_WORDS | (_KIND_WORDS if drop_kind_words else frozenset())
    return " ".join(t for t in tokenize(query) if t not in drop)


def _char_ngrams(text: str) -> Counter:
    """Character 3–5-grams within each word, padded with spaces."""
    grams = Counter()
    for word in _strip_accents(text.lower()).split():
        padded = f" {word} "
        for n in range(3, 6):
            for i in range(len(padded) - n + 1):
                grams[padded[i:i + n]] += 1
    return grams


class Catalog:
    """Title-level search over every file in the library, including media
    (videos, images) that have no extractable text. Entries are
    {file_name, drive_url, folder, details, kind}; 'kind' is filled in from
    the file extension when missing."""

    def __init__(self, entries: list):
        self.entries = [e for e in entries if not is_junk_file(e.get("file_name", ""))]
        for e in self.entries:
            if not e.get("kind"):
                e["kind"] = kind_of("", e.get("file_name", ""))
        self.vectors = []
        self.idf = {}
        if not self.entries:
            return
        entries = self.entries
        grams = [_char_ngrams(f"{searchable_title(e['file_name'])} {e['folder']} {e['details']}") for e in entries]
        df = Counter(g for doc in grams for g in doc)
        n = len(entries)
        self.idf = {g: math.log((1 + n) / (1 + c)) + 1 for g, c in df.items()}
        self.vectors = [self._normalise({g: c * self.idf[g] for g, c in doc.items()}) for doc in grams]

    @staticmethod
    def _normalise(vec: dict) -> dict:
        norm = math.sqrt(sum(v * v for v in vec.values())) or 1.0
        return {g: v / norm for g, v in vec.items()}

    def _scores(self, query: str, indices) -> list:
        """(score, index) for the given entries against an already-cleaned query."""
        q = self._normalise({g: c * self.idf[g] for g, c in _char_ngrams(query).items() if g in self.idf})
        if not q:
            return []
        return [(sum(w * self.vectors[i].get(g, 0.0) for g, w in q.items()), i) for i in indices]

    def _pick(self, scored, top_k: int, min_score: float) -> list:
        out, seen = [], set()
        for score, idx in sorted(scored, key=lambda s: -s[0]):
            if score < min_score or len(out) >= top_k:
                break
            entry = self.entries[idx]
            key = doc_key(entry["file_name"])
            if key in seen:
                continue
            seen.add(key)
            out.append(entry)
        return out

    def search(self, query: str, top_k: int = CATALOG_MATCHES, min_score: float = 0.12) -> list:
        if not self.vectors:
            return []
        cleaned = _strip_generic(query)
        if not cleaned:
            return []
        return self._pick(self._scores(cleaned, range(len(self.entries))), top_k, min_score)

    def list_kind(self, kind: str, query: str = "", top_k: int = MAX_LISTED,
                  min_score: float = 0.08) -> list:
        """Every resource of one type, for questions like "what films do you
        have?". Words left after removing the type and filler words narrow the
        list ("films in Luganda", "the God Man film"); if they match nothing of
        that type, nothing is returned and normal search answers instead."""
        indices = [i for i, e in enumerate(self.entries) if e.get("kind") == kind]
        if not indices:
            return []
        narrowing = _strip_generic(query, drop_kind_words=True)
        if not narrowing:
            # Files kept in a folder named for the type come first: for "what
            # movies do we have?", the films in "…/Movie/…" before meeting
            # recordings that are technically videos too.
            ordered = sorted(indices, key=lambda i: (
                not folder_matches_kind(kind, self.entries[i]["folder"]),
                self.entries[i]["folder"].lower(),
                display_name(self.entries[i]["file_name"]).lower()))
            return self._pick([(1.0, i) for i in ordered], top_k, 0.0)
        return self._pick(self._scores(narrowing, indices), top_k, min_score)

    def by_language(self, languages: list, query: str = "", top_k: int = 6) -> list:
        """Files whose title (or sheet details) names one of the languages,
        best match to the rest of the question first. Titles naming the
        language beat details that do."""
        if not languages or not self.entries:
            return []
        in_title = [i for i, e in enumerate(self.entries) if names_language(searchable_title(e["file_name"]), languages)]
        in_details = [i for i, e in enumerate(self.entries)
                      if i not in set(in_title) and names_language(e.get("details", ""), languages)]
        cleaned = _strip_generic(query)
        ranked = []
        for group in (in_title, in_details):
            scores = {i: 0.0 for i in group}
            if cleaned and group:
                scores.update({i: sc for sc, i in self._scores(cleaned, group)})
            ranked += sorted(group, key=lambda i: (-scores[i], self.entries[i]["folder"].lower(),
                                                   display_name(self.entries[i]["file_name"]).lower()))
        return self._pick([(1.0, i) for i in ranked], top_k, 0.0)
