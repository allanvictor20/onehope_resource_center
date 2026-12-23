"""
app/search/vectors.py
─────────────────────
Stores each passage's embedding in Postgres and finds the passages closest in
meaning to a question, using the pgvector extension (Postgres support for
storing lists of numbers and comparing them quickly). Neon and Supabase both
include pgvector.

The embeddings live in their own table, chunk_embeddings, created here the
first time meaning search is switched on rather than by a migration — so a
database without pgvector still works for everything else. When a document
changes, its passages are replaced; their embeddings are removed with them
(ON DELETE CASCADE) and the sync worker creates new ones.
"""

import logging
from typing import Optional

from sqlalchemy import text
from sqlalchemy.engine import Engine

from app.web.common import WEB_FOLDER
from app.core.text import doc_key, fix_mojibake

logger = logging.getLogger(__name__)

TABLE = "chunk_embeddings"


def _vector_literal(values) -> str:
    return "[" + ",".join(f"{float(v):.6g}" for v in values) + "]"


class VectorStore:
    def __init__(self, engine: Engine, dims: int, model: str):
        self.engine = engine
        self.dims = int(dims)
        self.model = model
        self.ready = False

    def ensure(self) -> bool:
        """Creates the extension, table and index if needed. If the stored
        embeddings came from a model with a different size, the table is
        rebuilt. Returns False (and meaning search stays off) if pgvector
        isn't available."""
        try:
            with self.engine.begin() as conn:
                conn.execute(text("CREATE EXTENSION IF NOT EXISTS vector"))
                current = conn.execute(text("""
                    SELECT a.atttypmod FROM pg_attribute a
                    WHERE a.attrelid = to_regclass(:t) AND a.attname = 'embedding'
                """), {"t": TABLE}).scalar()
                if current is not None and int(current) != self.dims:
                    logger.warning(f"Embedding size changed ({current} → {self.dims}); rebuilding {TABLE}")
                    conn.execute(text(f"DROP TABLE {TABLE}"))
                conn.execute(text(f"""
                    CREATE TABLE IF NOT EXISTS {TABLE} (
                        chunk_id  integer PRIMARY KEY REFERENCES chunks(id) ON DELETE CASCADE,
                        model     text NOT NULL,
                        embedding vector({self.dims}) NOT NULL
                    )
                """))
                conn.execute(text(f"""
                    CREATE INDEX IF NOT EXISTS ix_{TABLE}_hnsw
                    ON {TABLE} USING hnsw (embedding vector_cosine_ops)
                """))
                # Same size but a different model: those numbers aren't comparable.
                conn.execute(text(f"DELETE FROM {TABLE} WHERE model <> :m"), {"m": self.model})
            self.ready = True
        except Exception as e:
            logger.error(f"Meaning search is off — could not set up pgvector: {e}")
            self.ready = False
        return self.ready

    def missing(self, limit: int = 64) -> list:
        """Passages that don't have an embedding yet: [(chunk_id, text)]."""
        with self.engine.connect() as conn:
            rows = conn.execute(text(f"""
                SELECT c.id, c.title, c.text FROM chunks c
                LEFT JOIN {TABLE} e ON e.chunk_id = c.id
                WHERE e.chunk_id IS NULL ORDER BY c.id LIMIT :n
            """), {"n": limit}).all()
        return [(r.id, f"{r.title}\n{r.text}" if r.title else r.text) for r in rows]

    def save(self, rows: list) -> None:
        """rows: [(chunk_id, vector)]. Passages deleted meanwhile are skipped."""
        if not rows:
            return
        with self.engine.begin() as conn:
            conn.execute(text(f"""
                INSERT INTO {TABLE} (chunk_id, model, embedding)
                SELECT :id, :m, CAST(:v AS vector)
                WHERE EXISTS (SELECT 1 FROM chunks WHERE id = :id)
                ON CONFLICT (chunk_id) DO UPDATE SET model = EXCLUDED.model, embedding = EXCLUDED.embedding
            """), [{"id": cid, "m": self.model, "v": _vector_literal(vec)} for cid, vec in rows])

    def count(self) -> int:
        with self.engine.connect() as conn:
            return int(conn.execute(text(f"SELECT count(*) FROM {TABLE}")).scalar_one())

    def search(self, query_vector, limit: int = 40, file_id: Optional[str] = None,
               websites: bool = False) -> list:
        """Passages closest in meaning, best first (optionally from one file,
        or from the Website Information folder only)."""
        only = "WHERE c.file_id = :f" if file_id else "WHERE d.folder LIKE :web" if websites else ""
        # The index finds the nearest passages first and filters afterwards, so
        # it could miss most of a small group. "+ 0" compares them all instead.
        exact = " + 0" if only else ""
        with self.engine.connect() as conn:
            rows = conn.execute(text(f"""
                SELECT c.id AS chunk_id, c.text, c.location, d.name, d.drive_url, d.folder,
                       1 - (e.embedding <=> CAST(:q AS vector)) AS score
                FROM {TABLE} e
                JOIN chunks c ON c.id = e.chunk_id
                JOIN documents d ON d.file_id = c.file_id
                {only}
                ORDER BY (e.embedding <=> CAST(:q AS vector)){exact}
                LIMIT :n
            """), {"q": _vector_literal(query_vector), "n": limit, "f": file_id, "web": f"%{WEB_FOLDER}%"}).all()
        return [passage_dict(r) for r in rows]


def passage_dict(r) -> dict:
    name = fix_mojibake(r.name or "Unknown")
    return {
        "chunk_id": int(r.chunk_id),
        "text": r.text,
        "location": r.location,
        "file_name": name,
        "drive_url": r.drive_url or "",
        "folder": fix_mojibake(r.folder or "General"),
        "doc_key": doc_key(name),
        "score": float(r.score or 0.0),
    }


def embed_missing(vectors: Optional[VectorStore], embedder, batch: int = 64,
                  max_batches: Optional[int] = None) -> int:
    """Creates embeddings for passages that lack one. Returns how many."""
    if vectors is None or embedder is None or not vectors.ready:
        return 0
    done = batches = 0
    while max_batches is None or batches < max_batches:
        todo = vectors.missing(batch)
        if not todo:
            break
        vecs = embedder.embed_passages([t for _, t in todo])
        vectors.save([(cid, v) for (cid, _), v in zip(todo, vecs)])
        done += len(todo)
        batches += 1
        if batches % 10 == 0:
            logger.info(f"Embedded {done} passages so far…")
    if done:
        logger.info(f"Embedded {done} passages")
    return done
