"""
app/core/kinds.py
─────────────────
What kind of resource a file is (video, slides, PDF…), and which kind a
question asks for ("what films do we have?" → video).
"""

import re

_KIND_BY_MIME_PREFIX = {"video/": "video", "audio/": "audio", "image/": "image"}
_KIND_BY_MIME = {
    "application/pdf": "PDF document",
    "text/html": "website page",
    "application/vnd.google-apps.document": "Google Doc",
    "application/vnd.google-apps.presentation": "slides",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": "slides",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "Word document",
    "application/vnd.google-apps.spreadsheet": "spreadsheet",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "spreadsheet",
}


# Used when Drive gives no useful MIME type (sheet rows, octet-stream uploads,
# or .ts video files that some uploads report as application/octet-stream).
_KIND_BY_EXTENSION = {
    **dict.fromkeys(("mp4", "ts", "mov", "mkv", "avi", "m4v", "webm", "wmv", "mpg", "mpeg", "3gp"), "video"),
    **dict.fromkeys(("mp3", "wav", "m4a", "aac", "ogg", "wma", "flac"), "audio"),
    **dict.fromkeys(("png", "jpg", "jpeg", "gif", "webp", "heic", "svg"), "image"),
    "pdf": "PDF document",
    **dict.fromkeys(("pptx", "ppt"), "slides"),
    **dict.fromkeys(("docx", "doc"), "Word document"),
    **dict.fromkeys(("xlsx", "xls", "csv"), "spreadsheet"),
}


def kind_of(mime_type: str, name: str = "") -> str:
    mime_type = mime_type or ""
    for prefix, kind in _KIND_BY_MIME_PREFIX.items():
        if mime_type.startswith(prefix):
            return kind
    if mime_type in _KIND_BY_MIME:
        return _KIND_BY_MIME[mime_type]
    ext = name.rsplit(".", 1)[-1].lower() if "." in (name or "") else ""
    return _KIND_BY_EXTENSION.get(ext, "file")


# ── MEDIA-TYPE QUESTIONS ("what films do we have?") ───────────────────────────
# A question naming a type of resource is answered from the catalogue by type,
# because titles rarely contain the word the user asks with: nobody names a
# file "Lumo movie.mp4", and "movies" never matches "video".

_KIND_QUERY_PATTERNS = {
    "video": re.compile(r"\b(movies?|films?|videos?|trailers?|clips?|dvds?)\b", re.I),
    "audio": re.compile(r"\b(audios?|songs?|music|recordings?|podcasts?)\b", re.I),
    "image": re.compile(r"\b(images?|pictures?|photos?|photographs?|posters?|graphics?|logos?)\b", re.I),
    "slides": re.compile(r"\b(slides?|slideshows?|presentations?|powerpoints?|pptx?|decks?)\b", re.I),
}

# Words that name the type itself; dropped before narrowing within the type.
# ("trailer" is kept on purpose: "do you have trailers?" should narrow.)
_KIND_WORDS = frozenset("""
movie movies film films video videos clip clips dvd dvds audio audios recording recordings
image images picture pictures photo photos photograph photographs graphic graphics
slide slides slideshow slideshows presentation presentations powerpoint powerpoints ppt pptx deck decks
""".split())

# Words that appear in almost every question and almost every title. Left in,
# "what movies does OneHope have" matches every file with OneHope in its name.
_GENERIC_QUERY_WORDS = frozenset("""
onehope available resource resources material materials library list show give find need want
please tell know kind kinds type types got see access share send link links has provide
""".split())

MAX_LISTED = 12


# A question that names a kind of document is asking for that document, even if
# it mentions a film: "the curriculum that goes with The God Man film" wants the
# curriculum, not a list of videos.
_DOCUMENT_WORDS = re.compile(
    r"\b(curriculum|curricula|manuals?|guides?|guidebooks?|handbooks?|workbooks?|forms?|"
    r"documents?|pdfs?|booklets?|books?|reports?|worksheets?|brochures?|leaflets?|flyers?|"
    r"lesson plans?|transcripts?|scripts?)\b", re.I)

# "How do I train leaders to show the Lumo films?" asks how to do something,
# not which films exist — unless it also asks for a list.
_INSTRUCTIONAL = re.compile(r"^\s*(how|why|explain|describe|what is the (purpose|point))\b", re.I)
_LISTING = re.compile(r"\b(list|available|which|any|all|every|show me|how many|do (you|we) have|got)\b", re.I)


def requested_kind(query: str):
    """The media type a question asks for ("films in Luganda" → "video"), or None
    when the question is really about a document or about how to do something."""
    query = query or ""
    kind = next((k for k, pattern in _KIND_QUERY_PATTERNS.items() if pattern.search(query)), None)
    if kind is None:
        return None
    if _DOCUMENT_WORDS.search(query):
        return None
    if _INSTRUCTIONAL.match(query) and not _LISTING.search(query):
        return None
    return kind


def folder_matches_kind(kind: str, folder: str) -> bool:
    """True for a "Movie" folder when listing videos, a "Photos" folder for images…"""
    pattern = _KIND_QUERY_PATTERNS.get(kind)
    return bool(pattern and pattern.search(folder or ""))


# ── LANGUAGE QUESTIONS ("what do we have in Luganda?") ────────────────────────
# Titles often name the language of a version ("Luganda The GodMan…"). Without
# special handling, passages that merely mention Uganda crowd those files out.

LANGUAGES = (
    "Luganda", "Luo", "Acholi", "Lango", "Alur", "Lugbara", "Madi", "Ateso", "Karamojong",
    "Runyankole", "Runyankore", "Rukiga", "Rukiga-Runyankore", "Runyoro", "Rutooro", "Rutoro",
    "Lusoga", "Lumasaba", "Lugisu", "Samia", "Kakwa", "Kumam", "Swahili", "Kiswahili",
    "Kinyarwanda", "Kirundi", "Arabic", "French", "English",
)
_LANGUAGE_RE = re.compile(r"\b(" + "|".join(re.escape(l) for l in LANGUAGES) + r")\b", re.I)


def requested_languages(query: str) -> list:
    """Languages a question names, lower-case, in the order they appear."""
    found = []
    for m in _LANGUAGE_RE.finditer(query or ""):
        lang = m.group(1).lower()
        if lang not in found:
            found.append(lang)
    return found


def names_language(text: str, languages: list) -> bool:
    return any(lang in (m.group(1).lower() for m in _LANGUAGE_RE.finditer(text or "")) for lang in languages)
