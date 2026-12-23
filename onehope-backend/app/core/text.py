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


_EXTENSION_RE = re.compile(r"\.[A-Za-z0-9]{2,5}$")
_SITE_NAME_RE = re.compile(r"\s+\|\s+[^|]*\bwebsite$")


def searchable_title(file_name: str) -> str:
    """A title as search should see it: the file extension removed and
    run-together words split, so "CatalyzeExpressionVDSApril2025.pdf" can be
    found by "catalyze" or "April". The original spelling is kept too when it
    differs, so names like "1for50" still match as typed. (Postgres would
    otherwise read "Distribution Form.pdf" as the words "distribution" and
    "form.pdf".) Only search uses this; people still see display_name()."""
    base = _EXTENSION_RE.sub("", display_name(file_name)).strip()
    # "Uganda | Affect Destiny website" → "Uganda": otherwise every page of a
    # site would count as having the site's name in its title.
    base = _SITE_NAME_RE.sub("", base) or base
    split = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", base)                  # catalyzeExpression
    split = re.sub(r"(?<=[A-Z])(?=[A-Z][a-z])", " ", split)            # VDSApril → VDS April
    split = re.sub(r"(?<=[A-Za-z])(?=\d)|(?<=\d)(?=[A-Za-z])", " ", split)  # April2025
    split = " ".join(re.sub(r"[_\-./\\]+", " ", split).split())
    if split.lower() == base.lower():
        return split
    return f"{split} {base}".strip()
