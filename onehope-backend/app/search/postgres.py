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
import re
import time
from typing import Optional

from sqlalchemy import text
from sqlalchemy.engine import Engine

from app.search.index import TermCorrector
from app.search.tokens import _strip_accents
from app.search.ranking import MAX_CHUNKS_PER_DOC, TOP_K_CHUNKS, reciprocal_rank_fusion, select_results
from app.web.common import WEB_FOLDER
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
        self.reranker = None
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

    def _term_groups(self, conn, query: str, alternatives: dict) -> list:
        """The question's words as Postgres lexemes, one group per word: the
        word plus its other spellings or typo corrections. A group counts as a
        single word of the question, matched by any of its spellings — so a
        document that happens to use both "catalyse" and "catalyze" doesn't
        score as if it matched two words."""
        raw = [w for w in re.findall(r"(?u)\b\w\w+\b", query.lower())]
        words = list(dict.fromkeys(raw + [a for alts in alternatives.values() for a in alts]))
        if not words:
            return []
        rows = conn.execute(text("""
            SELECT w AS word, t.lexeme
            FROM unnest(CAST(:words AS text[])) AS w,
                 LATERAL unnest(to_tsvector('english', w)) AS t
        """), {"words": words}).all()
        lexemes = {}
        for r in rows:
            lexemes.setdefault(r.word, []).append(r.lexeme)
        groups, seen = [], set()
        for word in raw:
            group = set(lexemes.get(word, []))
            for alt in alternatives.get(_strip_accents(word), []):
                group |= set(lexemes.get(alt, []))
            key = frozenset(group)
            if group and key not in seen:
                seen.add(key)
                groups.append(sorted(group))
        return groups[:MAX_QUERY_TERMS]

    def keyword(self, query: str, limit: int = KEYWORD_CANDIDATES, alternatives: Optional[dict] = None,
                file_id: Optional[str] = None, websites: bool = False) -> list:
        if not query.strip() or not self.total_chunks:
            return []
        with self.engine.connect() as conn:
            groups = self._term_groups(conn, query, alternatives or {})
            if not groups:
                return []
            params, weights, parts, matchers = {"n": limit, "f": file_id, "web": f"%{WEB_FOLDER}%"}, [], [], []
            for i, group in enumerate(groups):
                names = []
                for j, lexeme in enumerate(group):
                    params[f"t{i}_{j}"] = lexeme
                    names.append(f"plainto_tsquery('simple', :t{i}_{j})")
                q = "(" + " || ".join(names) + ")"
                df = conn.execute(text(f"SELECT count(*) FROM chunks WHERE tsv @@ {q}"), params).scalar_one()
                if not df:
                    continue
                idf = math.log((1.0 + self.total_chunks) / (1.0 + df)) + 1.0     # smooth idf
                params[f"w{i}"] = idf
                weights.append(idf)
                matchers.append(q)
                # Per word: 1 for appearing at all, up to 0.5 more for being in
                # the title, up to 0.5 more for appearing often. Presence
                # dominates, so a word repeated 20 times can't outweigh a rarer
                # word that appears once.
                parts.append(f":w{i} * ((c.tsv @@ {q})::int"
                             f" + {TITLE_BONUS} * (ts_rank(CAST('{{0,0,0,1}}' AS float4[]), c.tsv, {q}) > 0)::int"
                             f" + {REPEAT_BONUS} * ts_rank(CAST('{{0,0,1,1}}' AS float4[]), c.tsv, {q}))")
            if not parts:
                return []
            only = "AND c.file_id = :f" if file_id else "AND d.folder LIKE :web" if websites else ""
            rows = conn.execute(text(f"""
                SELECT c.id AS chunk_id, c.text, c.location, d.name, d.drive_url, d.folder,
                       ({' + '.join(parts)}) AS score
                FROM chunks c JOIN documents d ON d.file_id = c.file_id
                WHERE c.tsv @@ ({' || '.join(matchers)}) {only}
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

    def meaning(self, query: str, limit: int = VECTOR_CANDIDATES, file_id: Optional[str] = None,
                websites: bool = False) -> list:
        if not self.meaning_search_on:
            return []
        try:
            return self.vectors.search(self.embedder.embed_query(query), limit, file_id=file_id,
                                       **({"websites": True} if websites else {}))
        except Exception as e:
            # Never let meaning search break an answer; keyword results still stand.
            logger.error(f"Meaning search failed, using keyword results only: {e}")
            return []

    def document_passages(self, file_id: str, query: str, limit: int, overview: bool) -> list:
        """Up to `limit` passages from one file, in the file's order: its
        opening passages for an overview, otherwise the best matches."""
        with self.engine.connect() as conn:
            rows = conn.execute(text("""
                SELECT c.id AS chunk_id, c.text, c.location, d.name, d.drive_url, d.folder, 0.0 AS score
                FROM chunks c JOIN documents d ON d.file_id = c.file_id
                WHERE c.file_id = :f
                ORDER BY c.ordinal, c.id
            """), {"f": file_id}).all()
        passages = [passage_dict(r) for r in rows]
        if overview or len(passages) <= limit:
            return passages[:limit]
        keyword = self.keyword(query, limit=200, alternatives=self.corrector.alternatives(query), file_id=file_id)
        meaning = self.meaning(query, limit=200, file_id=file_id)
        ranked = reciprocal_rank_fusion(keyword, meaning) if meaning else keyword
        chosen = {p["chunk_id"] for p in ranked[:limit]}
        if not chosen:
            return passages[:limit]
        return [p for p in passages if p["chunk_id"] in chosen]

    def search(self, query: str, top_k: int = TOP_K_CHUNKS, websites: bool = False) -> list:
        """The best passages for a question; websites=True looks only in the
        Website Information folder, where one document holds a whole site."""
        if not query.strip():
            return []
        t0 = time.time()
        keyword = self.keyword(query, limit=max(KEYWORD_CANDIDATES, top_k),
                               alternatives=self.corrector.alternatives(query), websites=websites)
        meaning = self.meaning(query, limit=max(VECTOR_CANDIDATES, top_k), websites=websites)
        ranked = reciprocal_rank_fusion(keyword, meaning) if meaning else keyword
        if self.reranker is not None and not websites:
            ranked = self.reranker.rerank(query, ranked)
        results = select_results(ranked, top_k, per_document=top_k if websites else MAX_CHUNKS_PER_DOC)
        logger.info(f"Search: {len(keyword)} keyword + {len(meaning)} meaning candidates → "
                    f"{len(results)} passages ({(time.time() - t0) * 1000:.0f} ms)")
        return results
