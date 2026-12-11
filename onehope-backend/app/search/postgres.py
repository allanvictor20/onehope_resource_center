"""
app/search/postgres.py
──────────────────────
Passage search that runs inside Postgres, so the web server keeps no search
index in memory and is ready as soon as it starts.

Keyword search
  Postgres full-text search turns every passage into "lexemes" (words reduced
  to their root: "families" → "famili") in the generated tsv column, indexed
  for fast lookup. A question is reduced the same way. Each of its words is
  weighted by how rare it is across the library — the inverse document
  frequency, the same idea the in-memory TF-IDF search uses — so a rare word
  like "spark" counts for more than a common one like "training". A passage
  scores mostly for containing each word at all, with smaller bonuses for the
  word being in the document's title and for appearing often.

Typos
  The same TermCorrector as the in-memory search adds the closest library word
  for anything misspelled, using a vocabulary the sync stores in sync_state.

Meaning
  When EMBEDDINGS=local, the passages closest in meaning are found too
  (app/search/vectors.py) and both lists are merged with reciprocal rank
  fusion (app/search/ranking.py).
"""

import json
import logging
import math
import time
from typing import Optional

from sqlalchemy import text
from sqlalchemy.engine import Engine

from app.search.index import TermCorrector
from app.search.ranking import TOP_K_CHUNKS, reciprocal_rank_fusion, select_results
from app.search.vectors import VectorStore, passage_dict

logger = logging.getLogger(__name__)

KEYWORD_CANDIDATES = 40
VECTOR_CANDIDATES = 40
MAX_QUERY_TERMS = 12
TITLE_BONUS = 0.5
REPEAT_BONUS = 0.5
VOCABULARY_KEY = "vocabulary"


class PostgresSearch:
    def __init__(self, engine: Engine, vectors: Optional[VectorStore] = None, embedder=None):
        self.engine = engine
        self.vectors = vectors
        self.embedder = embedder
        self.corrector = TermCorrector()
        self.total_chunks = 0

    # ── loading ───────────────────────────────────────────────────────────────

    def refresh(self, vocabulary_json: Optional[str]) -> None:
        with self.engine.connect() as conn:
            self.total_chunks = int(conn.execute(text("SELECT count(*) FROM chunks")).scalar_one())
        try:
            words = json.loads(vocabulary_json) if vocabulary_json else []
        except ValueError:
            words = []
        self.corrector = TermCorrector(words)

    @property
    def ready(self) -> bool:
        return self.total_chunks > 0

    @property
    def meaning_search_on(self) -> bool:
        return bool(self.vectors is not None and self.vectors.ready and self.embedder is not None)

    # ── searching ─────────────────────────────────────────────────────────────

    def _query_terms(self, conn, query: str) -> list:
        """The question's lexemes, in Postgres's own form, stop words removed."""
        rows = conn.execute(text("SELECT lexeme FROM unnest(to_tsvector('english', :q))"),
                            {"q": query}).all()
        return [r.lexeme for r in rows][:MAX_QUERY_TERMS]

    def keyword(self, query: str, limit: int = KEYWORD_CANDIDATES) -> list:
        if not query.strip() or not self.total_chunks:
            return []
        with self.engine.connect() as conn:
            terms = self._query_terms(conn, query)
            if not terms:
                return []
            params, weights, parts = {"n": limit}, [], []
            for i, term in enumerate(terms):
                params[f"t{i}"] = term
                df = conn.execute(text(
                    f"SELECT count(*) FROM chunks WHERE tsv @@ plainto_tsquery('simple', :t{i})"),
                    {f"t{i}": term}).scalar_one()
                if not df:
                    continue
                idf = math.log((1.0 + self.total_chunks) / (1.0 + df)) + 1.0     # smooth idf
                params[f"w{i}"] = idf
                weights.append(idf)
                q = f"plainto_tsquery('simple', :t{i})"
                # Per word: 1 for appearing at all, up to 0.5 more for being in
                # the title, up to 0.5 more for appearing often. Presence
                # dominates, so a word repeated 20 times can't outweigh a rarer
                # word that appears once.
                parts.append(f":w{i} * ((c.tsv @@ {q})::int"
                             f" + {TITLE_BONUS} * (ts_rank(CAST('{{0,0,0,1}}' AS float4[]), c.tsv, {q}) > 0)::int"
                             f" + {REPEAT_BONUS} * ts_rank(CAST('{{0,0,1,1}}' AS float4[]), c.tsv, {q}))")
            if not parts:
                return []
            any_term = " || ".join(f"plainto_tsquery('simple', :t{i})"
                                   for i in range(len(terms)) if f"w{i}" in params)
            rows = conn.execute(text(f"""
                SELECT c.id AS chunk_id, c.text, c.location, d.name, d.drive_url, d.folder,
                       ({' + '.join(parts)}) AS score
                FROM chunks c JOIN documents d ON d.file_id = c.file_id
                WHERE c.tsv @@ ({any_term})
                ORDER BY score DESC, c.id
                LIMIT :n
            """), params).all()
        # Scale so a passage matching every word strongly scores near 1.
        total = (sum(weights) or 1.0) * (1 + TITLE_BONUS + REPEAT_BONUS)
        out = []
        for r in rows:
            item = passage_dict(r)
            item["score"] = item["score"] / total
            out.append(item)
        return out

    def meaning(self, query: str, limit: int = VECTOR_CANDIDATES) -> list:
        if not self.meaning_search_on:
            return []
        try:
            return self.vectors.search(self.embedder.embed_query(query), limit)
        except Exception as e:
            # Never let meaning search break an answer; keyword results still stand.
            logger.error(f"Meaning search failed, using keyword results only: {e}")
            return []

    def search(self, query: str, top_k: int = TOP_K_CHUNKS) -> list:
        if not query.strip():
            return []
        t0 = time.time()
        keyword = self.keyword(self.corrector.expand(query))
        meaning = self.meaning(query)
        ranked = reciprocal_rank_fusion(keyword, meaning) if meaning else keyword
        results = select_results(ranked, top_k)
        logger.info(f"Search: {len(keyword)} keyword + {len(meaning)} meaning candidates → "
                    f"{len(results)} passages ({(time.time() - t0) * 1000:.0f} ms)")
        return results
