"""
app/search/index.py
───────────────────
In-memory passage search, using only numpy. Used when the database is SQLite
(local development). With Postgres, search runs inside the database instead
(app/search/postgres.py) and this index is never built.

  • SearchIndex   — TF-IDF (term frequency–inverse document frequency) over
    document passages, using single words and word pairs.
  • TermCorrector — adds the closest library word for misspelled query words
    ("sparck" → "spark"). Also used by the Postgres search.

Why not scikit-learn? Importing it (with scipy) costs ~130 MB, a quarter of
Render's free 512 MB. The few pieces needed — tokenising, feature hashing,
TF-IDF weighting and cosine similarity — are small and implemented here with
the same formulas (smooth idf, sublinear tf, L2-normalised vectors).

Memory notes:
  • each document's text is kept once, as compact UTF-8 bytes, and a passage
    is just (document, start byte, end byte);
  • documents are consumed one at a time from an iterator;
  • TF-IDF weighting is done in place, block by block, so building the index
    needs little more memory than the finished index.
"""

import math
from array import array
from collections import Counter, defaultdict
from difflib import SequenceMatcher
from typing import Iterable

import numpy as np

from app.core.chunking import _chunk_ranges
from app.core.text import doc_key, fix_mojibake, searchable_title
from app.search.ranking import MAX_CHUNKS_PER_DOC, TOP_K_CHUNKS, select_results
from app.web.common import WEB_FOLDER
from app.search.tokens import STOP_WORDS, _TOKEN_RE, _strip_accents, tokenize

MIN_SCORE = 0.03
HASH_BITS = 20
_HASH_MASK = (1 << HASH_BITS) - 1


def _features(tokens: list) -> Counter:
    """Hashed counts of words and adjacent word pairs. Python's hash() is
    stable within one process, and the index is always built and queried in
    the same process, so this is safe."""
    feats = Counter(hash(t) & _HASH_MASK for t in tokens)
    feats.update(hash((a, b)) & _HASH_MASK for a, b in zip(tokens, tokens[1:]))
    return feats


def _byte_offsets(text: str, spans):
    """Maps the character offsets used by spans to UTF-8 byte offsets, in a
    single pass over the text (only needed for non-ASCII documents)."""
    positions = sorted({p for span in spans for p in span})
    mapping, char_pos, byte_pos = {}, 0, 0
    for p in positions:
        byte_pos += len(text[char_pos:p].encode("utf-8"))
        char_pos = p
        mapping[p] = byte_pos
    return mapping.__getitem__


# ── SPELLING CORRECTOR ────────────────────────────────────────────────────────

class TermCorrector:
    """Adds the closest library word for each query word the library doesn't
    contain. Candidates must share the first letter and be within two letters
    in length — typos almost always keep the first letter, and this stops e.g.
    "Luganda" being "corrected" to "uganda"."""

    def __init__(self, vocabulary: Iterable[str] = ()):
        self.known = {t for t in vocabulary if len(t) >= 4 and t.isalpha()}
        self.by_shape = defaultdict(list)
        for t in self.known:
            self.by_shape[(t[0], len(t))].append(t)

    def alternatives(self, query: str, min_sim: float = 0.8) -> dict:
        """Other words to search for each query word: its British/American
        spelling ("catalyse" → "catalyze") when the library has it — even if the
        word typed is itself in the library, since different documents may
        spell it differently — and, for words the library doesn't contain at
        all, the closest library word ("sparck" → "spark")."""
        if not self.known:
            return {}
        tokens = [t for t in _TOKEN_RE.findall(_strip_accents(query.lower()))
                  if len(t) >= 5 and t.isalpha() and t not in STOP_WORDS][:8]
        out = {}
        for token in tokens:
            alts = [v for v in spelling_variants(token) if v in self.known]
            if token not in self.known and not alts:
                best, best_sim = None, min_sim
                for length in range(len(token) - 2, len(token) + 3):
                    for term in self.by_shape.get((token[0], length), ()):
                        sim = SequenceMatcher(None, token, term).ratio()
                        if sim > best_sim or (sim == best_sim and best is not None and term < best):
                            best, best_sim = term, sim
                if best:
                    alts.append(best)
            if alts:
                out[token] = alts
        return out

    def expand(self, query: str, min_sim: float = 0.8) -> str:
        """The query with every alternative word added (for the in-memory search)."""
        extra = []
        for alts in self.alternatives(query, min_sim).values():
            extra += [a for a in alts if a not in extra]
        return f"{query} {' '.join(extra)}" if extra else query


# Word endings that differ between British and American spelling.
_SPELLING_PAIRS = (
    ("isation", "ization"), ("isations", "izations"),
    ("ising", "izing"), ("ised", "ized"), ("ises", "izes"), ("ise", "ize"),
    ("ysing", "yzing"), ("ysed", "yzed"), ("yses", "yzes"), ("yse", "yze"),
    ("ours", "ors"), ("our", "or"), ("oured", "ored"), ("ouring", "oring"),
    ("tre", "ter"), ("tres", "ters"),
    ("elled", "eled"), ("elling", "eling"), ("ogue", "og"),
)


def spelling_variants(word: str) -> list:
    """The other spelling(s) of a word, by ending: "catalyse" → ["catalyze"]."""
    out = []
    for british, american in _SPELLING_PAIRS:
        for a, b in ((british, american), (american, british)):
            if word.endswith(a) and len(word) - len(a) >= 3:
                variant = word[: -len(a)] + b
                if variant != word and variant not in out:
                    out.append(variant)
    return out


# ── PASSAGE SEARCH ────────────────────────────────────────────────────────────

class SearchIndex:
    def __init__(self, docs: Iterable[dict] = ()):
        self.doc_texts: list = []          # UTF-8 bytes, whitespace normalised
        self.doc_names: list = []
        self.doc_urls: list = []
        self.doc_folders: list = []
        self.doc_keys: list = []
        self.corrector = TermCorrector()
        self.idf = None

        chunk_doc, chunk_start, chunk_end = array("i"), array("q"), array("q")
        feat_ids, feat_vals, row_ptr = array("i"), array("f"), array("q", [0])
        vocabulary: set = set()

        for doc in docs:
            text = doc.pop("text", None)         # let the caller's copy go
            words = text.split() if text else []
            del text
            if not words:
                continue
            name = fix_mojibake(doc.get("name") or doc.get("file_name") or "Unknown")
            title_tokens = tokenize(searchable_title(name))
            d = len(self.doc_texts)
            normalised = " ".join(words)
            encoded = normalised.encode("utf-8")

            starts, pos = [], 0
            for w in words:
                starts.append(pos)
                pos += len(w) + 1
            spans = [(starts[a], starts[b - 1] + len(words[b - 1])) for a, b in _chunk_ranges(len(words))]
            byte_of = (lambda c: c) if len(encoded) == len(normalised) else _byte_offsets(normalised, spans)

            for cs, ce in spans:
                tokens = tokenize(normalised[cs:ce])
                vocabulary.update(tokens)
                # Title words are included so questions naming a resource find it.
                feats = _features(title_tokens + tokens)
                feat_ids.extend(feats.keys())
                feat_vals.extend(feats.values())
                row_ptr.append(len(feat_ids))
                chunk_doc.append(d)
                chunk_start.append(byte_of(cs))
                chunk_end.append(byte_of(ce))

            vocabulary.update(title_tokens)
            self.doc_texts.append(encoded)
            self.doc_names.append(name)
            self.doc_urls.append(doc.get("drive_url", ""))
            self.doc_folders.append(fix_mojibake(doc.get("folder") or "General"))
            self.doc_keys.append(doc_key(name))
            del words, starts, spans, normalised

        self.chunk_doc = np.frombuffer(chunk_doc, dtype=np.int32)
        self.chunk_start = np.frombuffer(chunk_start, dtype=np.int64)
        self.chunk_end = np.frombuffer(chunk_end, dtype=np.int64)
        if len(self.chunk_doc):
            self._build_matrix(np.frombuffer(feat_ids, dtype=np.int32),
                               np.frombuffer(feat_vals, dtype=np.float32),
                               np.frombuffer(row_ptr, dtype=np.int64))
            self.corrector = TermCorrector(vocabulary)

    BLOCK = 1 << 20     # entries processed at a time, to avoid big temporary arrays

    def _build_matrix(self, cols, vals, row_ptr) -> None:
        """TF-IDF weights + L2 normalisation, done in place and in blocks."""
        n_rows, nnz = len(row_ptr) - 1, len(cols)
        df = np.bincount(cols, minlength=_HASH_MASK + 1)
        self.idf = (np.log((1.0 + n_rows) / (1.0 + df)) + 1.0).astype(np.float32)   # smooth idf
        del df
        lengths = np.diff(row_ptr)
        norms = np.zeros(n_rows, dtype=np.float32)
        r0 = 0
        while r0 < n_rows:
            # A block of whole rows holding roughly BLOCK entries.
            r1 = int(np.searchsorted(row_ptr, row_ptr[r0] + self.BLOCK, side="right"))
            r1 = min(max(r1 - 1, r0 + 1), n_rows)
            a, b = row_ptr[r0], row_ptr[r1]
            seg = vals[a:b]
            np.log(seg, out=seg)
            seg += 1.0                                              # sublinear tf
            seg *= self.idf[cols[a:b]]
            local_rows = np.repeat(np.arange(r1 - r0, dtype=np.int32), lengths[r0:r1])
            norms[r0:r1] = np.sqrt(np.bincount(local_rows, weights=seg * seg, minlength=r1 - r0))
            r0 = r1
        norms[norms == 0] = 1.0
        r0 = 0
        while r0 < n_rows:
            r1 = int(np.searchsorted(row_ptr, row_ptr[r0] + self.BLOCK, side="right"))
            r1 = min(max(r1 - 1, r0 + 1), n_rows)
            a, b = row_ptr[r0], row_ptr[r1]
            vals[a:b] /= np.repeat(norms[r0:r1], lengths[r0:r1])
            r0 = r1
        # Kept row-wise: a query scans for its few terms (fast enough, and no
        # big re-sort of the whole matrix is needed).
        self.cols, self.vals, self.row_ptr = cols, vals, row_ptr
        assert len(self.vals) == nnz

    @property
    def ready(self) -> bool:
        return self.idf is not None

    @property
    def num_chunks(self) -> int:
        return len(self.chunk_doc)

    @property
    def num_docs(self) -> int:
        return len(set(self.doc_keys))

    def chunk(self, i: int, score: float = 0.0) -> dict:
        d = int(self.chunk_doc[i])
        raw = self.doc_texts[d][int(self.chunk_start[i]):int(self.chunk_end[i])]
        return {
            "text": raw.decode("utf-8", errors="ignore"),
            "file_name": self.doc_names[d],
            "drive_url": self.doc_urls[d],
            "folder": self.doc_folders[d],
            "doc_key": self.doc_keys[d],
            "score": score,
            "location": None,
            "chunk_id": int(i),
        }

    def scores(self, query: str) -> np.ndarray:
        feats = _features(tokenize(self.corrector.expand(query)))
        if not feats:
            return np.zeros(self.num_chunks, dtype=np.float32)
        q_feats = np.array(sorted(feats), dtype=np.int32)
        q_weights = np.array([(1.0 + math.log(feats[f])) * float(self.idf[f]) for f in q_feats],
                             dtype=np.float32)
        q_weights /= float(np.linalg.norm(q_weights)) or 1.0
        hits = np.flatnonzero(np.isin(self.cols, q_feats))
        rows = np.searchsorted(self.row_ptr, hits, side="right") - 1
        weights = q_weights[np.searchsorted(q_feats, self.cols[hits])] * self.vals[hits]
        return np.bincount(rows, weights=weights, minlength=self.num_chunks).astype(np.float32)

    def document_passages(self, file_id: str, query: str, limit: int, overview: bool) -> list:
        """Up to `limit` passages from one file, in order (see app/search/focus.py)."""
        docs = [d for d, url in enumerate(self.doc_urls) if file_id and file_id in (url or "")]
        if not docs or not self.ready:
            return []
        idx = np.flatnonzero(np.isin(self.chunk_doc, docs))
        if overview or len(idx) <= limit:
            return [self.chunk(int(i)) for i in idx[:limit]]
        scores = self.scores(query)[idx]
        if not scores.any():
            return [self.chunk(int(i)) for i in idx[:limit]]
        best = set(idx[np.argsort(-scores, kind="stable")[:limit]].tolist())
        return [self.chunk(int(i)) for i in idx if int(i) in best]

    def search(self, query: str, top_k: int = TOP_K_CHUNKS, websites: bool = False) -> list:
        if not self.ready or not query.strip():
            return []
        scores = self.scores(query)
        if websites:
            in_folder = np.array([WEB_FOLDER in f for f in self.doc_folders], dtype=np.float32)
            scores = scores * in_folder[self.chunk_doc]
        candidates = np.flatnonzero(scores >= MIN_SCORE)
        candidates = candidates[np.argsort(-scores[candidates], kind="stable")]
        return select_results((self.chunk(i, float(scores[i])) for i in candidates), top_k,
                              per_document=top_k if websites else MAX_CHUNKS_PER_DOC)
