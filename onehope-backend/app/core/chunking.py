"""
app/core/chunking.py
────────────────────
Splitting document text into overlapping passages of about 300 words.
"""

CHUNK_SIZE_WORDS = 300
CHUNK_OVERLAP_WORDS = 60


def _chunk_ranges(n_words: int, size: int = CHUNK_SIZE_WORDS, overlap: int = CHUNK_OVERLAP_WORDS):
    """(first_word, end_word) for overlapping passages of ~size words."""
    start = 0
    while start < n_words:
        yield start, min(start + size, n_words)
        if start + size >= n_words:
            break
        start += size - overlap


def chunk_text(text: str, size: int = CHUNK_SIZE_WORDS, overlap: int = CHUNK_OVERLAP_WORDS) -> list:
    """Splits text into overlapping passages of ~size words."""
    words = text.split()
    return [" ".join(words[a:b]) for a, b in _chunk_ranges(len(words), size, overlap)]


# ── PASSAGES THAT KNOW WHERE THEY CAME FROM ───────────────────────────────────
# Extractors return "sections": (label, text) pairs, where label is
#   ("Page", 3) or ("Slide", 12) for numbered parts,
#   a plain string such as "Sheet: Budget", or
#   None when the format has no natural parts (a Google Doc export).
# Passages are cut exactly as chunk_text() cuts the joined text — same size,
# same overlap — but each one also says which pages or slides it covers, so an
# answer can point people to "Pages 12–13 of the Mentorship Manual".

def describe_location(labels) -> "str | None":
    """("Page", 3), ("Page", 4) → "Pages 3–4"; ("Slide", 7) → "Slide 7"."""
    distinct = []
    for label in labels:
        if label is not None and (not distinct or distinct[-1] != label):
            distinct.append(label)
    if not distinct:
        return None
    first, last = distinct[0], distinct[-1]
    if all(isinstance(x, tuple) for x in distinct) and len({x[0] for x in distinct}) == 1:
        unit = first[0]
        if first[1] == last[1]:
            return f"{unit} {first[1]}"
        return f"{unit}s {first[1]}–{last[1]}"
    as_text = [x if isinstance(x, str) else f"{x[0]} {x[1]}" for x in (first, last)]
    return as_text[0] if as_text[0] == as_text[1] else f"{as_text[0]} – {as_text[1]}"


def chunk_sections(sections, size: int = CHUNK_SIZE_WORDS, overlap: int = CHUNK_OVERLAP_WORDS) -> list:
    """[{"ordinal", "text", "location"}] for a document given as sections."""
    words, labels = [], []
    for label, text in sections or ():
        part = (text or "").split()
        words.extend(part)
        labels.extend([label] * len(part))
    return [
        {"ordinal": i, "text": " ".join(words[a:b]), "location": describe_location(labels[a:b])}
        for i, (a, b) in enumerate(_chunk_ranges(len(words), size, overlap))
    ]
