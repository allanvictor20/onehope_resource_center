"""
app/search/ranking.py
─────────────────────
Choosing which passages the AI model sees, whichever search found them.

The rules (unchanged from the original search):
  • skip exact duplicate text (the same file uploaded twice);
  • never show two formats of the same lesson (its PDF and its PPTX) —
    whichever file ranks first wins;
  • at most MAX_CHUNKS_PER_DOC passages per document, so one long manual
    can't crowd out everything else.
"""

from collections import defaultdict
from typing import Iterable

TOP_K_CHUNKS = 6
MAX_CHUNKS_PER_DOC = 2
RRF_K = 60          # standard constant for reciprocal rank fusion


def select_results(ranked_chunks: Iterable[dict], top_k: int = TOP_K_CHUNKS,
                   per_document: int = MAX_CHUNKS_PER_DOC) -> list:
    """Takes passages best-first (each with text, file_name and doc_key) and
    returns up to top_k of them after applying the rules above. The input may
    be a lazy generator; it is only read as far as needed."""
    results, per_doc, first_file, seen_text = [], defaultdict(int), {}, set()
    for chunk in ranked_chunks:
        if len(results) >= top_k:
            break
        key = chunk["doc_key"]
        fingerprint = hash(chunk["text"][:300])
        if fingerprint in seen_text:
            continue
        if first_file.setdefault(key, chunk["file_name"]) != chunk["file_name"]:
            continue
        if per_doc[key] >= per_document:
            continue
        seen_text.add(fingerprint)
        per_doc[key] += 1
        results.append(chunk)
    return results


def reciprocal_rank_fusion(*rankings: list, key: str = "chunk_id", k: int = RRF_K) -> list:
    """Merges several best-first lists into one. Each item scores
    1 / (k + its rank) in every list it appears in, so something ranked well by
    either keyword search or meaning search rises to the top, and something
    ranked well by both rises highest. Items keep their first-seen data."""
    scores, items = defaultdict(float), {}
    for ranking in rankings:
        for rank, item in enumerate(ranking, 1):
            scores[item[key]] += 1.0 / (k + rank)
            items.setdefault(item[key], item)
    ordered = sorted(scores, key=lambda i: -scores[i])
    return [{**items[i], "score": scores[i]} for i in ordered]
