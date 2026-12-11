"""
app/search/embeddings.py
────────────────────────
Search by meaning. An embedding model turns a piece of text into a list of
numbers (here 384 of them) that represents what it means; texts that mean
similar things get similar numbers even when they share no words. So "how do
I disciple teenagers?" can find a passage about a "mentorship programme for
youth".

The model (BAAI/bge-small-en-v1.5, about 70 MB) runs inside the app through
the fastembed library — no API key, no account, no cost. It is downloaded
from Hugging Face the first time it is used and loaded lazily, so nothing
happens (and no memory is used) unless EMBEDDINGS=local.
"""

import logging
import threading
from typing import Iterable, Optional

from app.config import Settings

logger = logging.getLogger(__name__)


class LocalEmbedder:
    """Wraps a fastembed model. Thread-safe; loads the model on first use."""

    def __init__(self, model_name: str, cache_dir: Optional[str] = None):
        self.name = model_name
        self.cache_dir = cache_dir
        self._model = None
        self._lock = threading.Lock()
        self.dims = self._known_dims(model_name)

    @staticmethod
    def _known_dims(model_name: str) -> Optional[int]:
        try:
            from fastembed import TextEmbedding
            for m in TextEmbedding.list_supported_models():
                if m.get("model") == model_name:
                    return int(m["dim"])
        except Exception as e:                      # fastembed missing or changed
            logger.warning(f"Could not look up embedding size for {model_name}: {e}")
        return None

    def _load(self):
        with self._lock:
            if self._model is None:
                from fastembed import TextEmbedding
                logger.info(f"Loading embedding model {self.name}…")
                # One thread keeps memory low on small servers.
                self._model = TextEmbedding(self.name, cache_dir=self.cache_dir, threads=1)
                logger.info("Embedding model ready.")
        return self._model

    def embed_passages(self, texts: Iterable[str]) -> list:
        vectors = [v.tolist() for v in self._load().passage_embed(list(texts))]
        if vectors and self.dims is None:
            self.dims = len(vectors[0])
        return vectors

    def embed_query(self, text: str) -> list:
        vector = next(iter(self._load().query_embed([text]))).tolist()
        if self.dims is None:
            self.dims = len(vector)
        return vector

    def warm_up(self) -> None:
        """Loads the model in the background so the first question isn't slow."""
        def run():
            try:
                self.embed_query("warm up")
            except Exception as e:
                logger.error(f"Embedding model failed to load — meaning search is off: {e}")
        threading.Thread(target=run, daemon=True, name="embedding-warm-up").start()


def build_embedder(settings: Settings):
    """The configured embedder, or None when EMBEDDINGS=off."""
    if settings.embeddings != "local":
        return None
    embedder = LocalEmbedder(settings.embedding_model, settings.embedding_cache_dir)
    if embedder.dims is None:
        logger.error(f"EMBEDDINGS=local but model {settings.embedding_model} is not available "
                     f"(is fastembed installed?). Meaning search is off.")
        return None
    return embedder
