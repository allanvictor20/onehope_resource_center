"""
app/search/context.py
─────────────────────
Packs the best passages into the text block the AI model is given.
"""

from app.core.text import display_name

MAX_CONTEXT_CHARS = 12000


def build_context(chunks: list, max_chars: int = MAX_CONTEXT_CHARS):
    """Returns (context_text, chunks_actually_included)."""
    parts, used, total = [], [], 0
    for chunk in chunks:
        where = f" — {chunk['location']}" if chunk.get("location") else ""
        block = f"[From: {display_name(chunk['file_name'])}{where}]\n{chunk['text']}"
        if total + len(block) > max_chars:
            remaining = max_chars - total
            if remaining > 500:
                parts.append(block[:remaining] + "…")
                used.append(chunk)
            break
        parts.append(block)
        used.append(chunk)
        total += len(block)
    return "\n\n".join(parts), used
