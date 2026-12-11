"""
app/core/text.py
────────────────
Small helpers for cleaning and comparing document titles. Pure functions with
no outside dependencies, used everywhere.
"""

import re


# ── TEXT CLEAN-UP ─────────────────────────────────────────────────────────────

def fix_mojibake(value: str) -> str:
    """
    Repairs UTF-8 text that was wrongly decoded as Latin-1
    (e.g. 'ð\\x9f\\x93\\x84 Manual.pdf' → '📄 Manual.pdf').
    Returns the input unchanged if it isn't mojibake.
    """
    if not isinstance(value, str) or not value:
        return value
    if not re.search(r"[À-ÿ][\u0080-¿]", value):
        return value
    try:
        return value.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return value


def doc_key(file_name: str) -> str:
    """
    A normalised identity for a document title, so that the PDF and PPTX
    exports of the same lesson (or 'X (1).pdf' copies) count as one document.
    """
    name = fix_mojibake(file_name or "").lower()
    name = re.sub(r"\.(pdf|pptx?|docx?|xlsx?|csv|txt)$", "", name.strip())
    name = re.sub(r"\s*-\s*read-only\s*$", "", name)
    name = re.sub(r"\s*\(\d+\)\s*$", "", name)
    name = re.sub(r"\[\d+\]", "", name)
    name = re.sub(r"[^a-z0-9]+", " ", name)
    return name.strip()


def display_name(file_name: str) -> str:
    """Title as shown to users: mojibake fixed, leading emoji/markers stripped."""
    name = fix_mojibake(file_name or "").strip()
    return re.sub(r"^[^\w(\[]+", "", name).strip() or name


# Operating-system clutter that gets uploaded along with real folders.
_JUNK_NAMES = frozenset({".ds_store", "thumbs.db", "desktop.ini"})


def is_junk_file(name: str) -> bool:
    """True for files nobody ever wants as a resource (.DS_Store, ._ copies,
    Office lock files), with or without a leading 📄 marker."""
    base = fix_mojibake(name or "").strip().rsplit("/", 1)[-1].lower()
    base = re.sub(r"^[^\w.~]+", "", base)     # strip 📄 markers but keep a leading dot
    return base in _JUNK_NAMES or base.startswith("._") or base.startswith("~$")
