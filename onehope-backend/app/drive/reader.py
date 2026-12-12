"""
app/drive/reader.py
───────────────────
Fetches files from Google Drive with a service account and extracts their text.
Supports: PDF, Google Docs / Slides / Sheets, .pptx, .docx, .xlsx

Text comes back as "sections" — one per PDF page, slide or spreadsheet tab —
so passages can say where they came from (see app/core/chunking.py). Joining
the sections with newlines gives exactly the text this module always produced.

Built to stay small in memory (the server has 512 MB):
  • files are streamed to a temporary file on disk, never held whole in memory;
  • PDFs are read page by page with pdfium (fast, and far lighter than
    pdfplumber);
  • .pptx/.docx text is read straight from the XML inside the file, so
    embedded images and videos are never loaded;
  • each document's text is capped at MAX_CHARS_PER_DOC (spreadsheets lower).
"""

import os
import re
import json
import time
import shutil
import logging
import tempfile
import zipfile
from html import unescape
from typing import Optional
from xml.etree import ElementTree

from google.oauth2 import service_account
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseDownload
from googleapiclient.errors import HttpError

from app.drive import legacy
from app.config import get_settings

logger = logging.getLogger(__name__)

# ── MIME TYPE ROUTING ─────────────────────────────────────────────────────────

EXTRACTABLE_TYPES = {
    "application/pdf": "pdf",
    "application/vnd.google-apps.document": "gdoc",
    "application/vnd.google-apps.presentation": "gslides",
    "application/vnd.google-apps.spreadsheet": "gsheet",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation": "pptx",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": "xlsx",
    # Older formats and plain text (see app/drive/legacy.py)
    "application/vnd.ms-powerpoint": "ppt",
    "application/msword": "doc",
    "application/vnd.ms-excel": "xls",
    "text/csv": "csv",
    "text/plain": "txt",
}
_NEEDS_A_PROGRAM = {"doc", "xls"}        # read with antiword / catdoc when installed

SKIP_TYPES = {"application/octet-stream"}

# Upper bound on text kept per document (whole manuals, not just page 1).
MAX_CHARS_PER_DOC = get_settings().max_chars_per_doc
# Spreadsheets are mostly numbers and grids; keep less of them.
MAX_CHARS_PER_SHEET = get_settings().max_chars_per_sheet
MAX_RETRIES = 3
RETRY_BACKOFF = 2  # seconds; doubles each retry
DOWNLOAD_CHUNK = 4 * 1024 * 1024


# ── SERVICE ACCOUNT SETUP ─────────────────────────────────────────────────────

def get_drive_service(creds_raw: str = None):
    scopes = ["https://www.googleapis.com/auth/drive.readonly"]

    if creds_raw is None:
        creds_raw = get_settings().google_service_account_json
    if not creds_raw:
        raise EnvironmentError(
            "GOOGLE_SERVICE_ACCOUNT_JSON environment variable is not set. "
            "See .env.example for instructions."
        )

    try:
        creds_dict = json.loads(creds_raw)
    except json.JSONDecodeError as e:
        raise ValueError(f"GOOGLE_SERVICE_ACCOUNT_JSON is not valid JSON: {e}")

    creds = service_account.Credentials.from_service_account_info(creds_dict, scopes=scopes)
    return build("drive", "v3", credentials=creds, cache_discovery=False)


# ── FILE ID EXTRACTION ────────────────────────────────────────────────────────

_FILE_ID_PATTERNS = [
    r"/file/d/([a-zA-Z0-9_-]+)",
    r"/document/d/([a-zA-Z0-9_-]+)",
    r"/presentation/d/([a-zA-Z0-9_-]+)",
    r"/spreadsheets/d/([a-zA-Z0-9_-]+)",
    r"[?&]id=([a-zA-Z0-9_-]+)",
]


def extract_file_id(drive_url: str) -> Optional[str]:
    for pattern in _FILE_ID_PATTERNS:
        match = re.search(pattern, drive_url or "")
        if match:
            return match.group(1)
    logger.warning(f"Could not extract file ID from URL: {drive_url}")
    return None


# ── RETRY HELPER ─────────────────────────────────────────────────────────────

def _retry_call(fn, *args, max_retries=MAX_RETRIES, **kwargs):
    """Calls fn and retries on Drive 429/5xx errors with exponential backoff."""
    delay = RETRY_BACKOFF
    for attempt in range(1, max_retries + 1):
        try:
            return fn(*args, **kwargs)
        except HttpError as e:
            status = e.resp.status if hasattr(e, "resp") else 0
            if status in (429, 500, 502, 503, 504) and attempt < max_retries:
                logger.warning(f"Drive API error {status}, retry {attempt}/{max_retries} in {delay}s...")
                time.sleep(delay)
                delay *= 2
            else:
                raise


# ── ENTRY POINTS ──────────────────────────────────────────────────────────────

def is_media(mime_type: str) -> bool:
    return mime_type in SKIP_TYPES or mime_type.split("/")[0] in ("video", "audio", "image")


def is_extractable(mime_type: str) -> bool:
    kind = EXTRACTABLE_TYPES.get(mime_type)
    if kind is None:
        return False
    return kind not in _NEEDS_A_PROGRAM or kind in legacy.available_kinds()


def extract_sections(file_id: str, mime_type: str, name: str, service) -> list:
    """
    Extracts a Drive file's text as [(label, text), …] sections.
    Raises on failure so the caller can record the error.
    """
    kind = EXTRACTABLE_TYPES[mime_type]
    if kind in ("gdoc", "gslides", "gsheet"):
        export_type = "text/csv" if kind == "gsheet" else "text/plain"
        logger.info(f"  → Exporting {kind}: {name}")
        content = _retry_call(service.files().export(fileId=file_id, mimeType=export_type).execute)
        limit = MAX_CHARS_PER_SHEET if kind == "gsheet" else MAX_CHARS_PER_DOC
        return _clean_sections([(None, content.decode("utf-8", errors="replace"))], limit)

    tmp_dir = tempfile.mkdtemp(prefix="onehope-")
    try:
        path = os.path.join(tmp_dir, "file")
        logger.info(f"  → Downloading {kind}: {name}")
        _download_to_file(file_id, service, path)
        return extract_sections_from_path(path, kind)
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def extract_text(file_id: str, mime_type: str, name: str, service) -> str:
    """The file's text as one string (the sections joined by newlines)."""
    return join_sections(extract_sections(file_id, mime_type, name, service))


def extract_sections_from_path(path: str, kind: str) -> list:
    """Extracts sections from a local file. kind is pdf, pptx, docx or xlsx."""
    extractor = {"pdf": _pdf_sections, "pptx": _pptx_sections,
                 "docx": _docx_sections, "xlsx": _xlsx_sections,
                 "ppt": lambda p, _limit: legacy.ppt_sections(p),
                 "doc": lambda p, _limit: legacy.doc_sections(p),
                 "xls": lambda p, _limit: legacy.xls_sections(p),
                 "csv": _plain_text_sections, "txt": _plain_text_sections}[kind]
    limit = MAX_CHARS_PER_SHEET if kind in ("xlsx", "xls", "csv") else MAX_CHARS_PER_DOC
    return _clean_sections(extractor(path, limit), limit)


def extract_text_from_path(path: str, kind: str) -> str:
    """Extracts text from a local file. kind is pdf, pptx, docx or xlsx."""
    return join_sections(extract_sections_from_path(path, kind))


def join_sections(sections: list) -> str:
    return "\n".join(text for _, text in sections)


def _plain_text_sections(path: str, limit: int) -> list:
    with open(path, "rb") as f:
        raw = f.read(limit * 4)
    return [(None, raw.decode("utf-8-sig", errors="replace"))]


def _clean_sections(sections: list, limit: int) -> list:
    """Removes NUL characters and cuts the sections so that, joined with
    newlines, they are at most `limit` characters — the same text the old
    single-string extractors returned."""
    out, total = [], 0
    for label, text in sections:
        text = (text or "").replace("\x00", "")
        sep = 1 if out else 0
        room = limit - total - sep
        if room < 0 or (room == 0 and out):
            break
        if len(text) > room:
            text = text[:room]
        out.append((label, text))
        total += sep + len(text)
        if total >= limit:
            break
    return out


def _download_to_file(file_id: str, service, path: str) -> None:
    request = service.files().get_media(fileId=file_id, supportsAllDrives=True)
    with open(path, "wb") as fh:
        downloader = MediaIoBaseDownload(fh, request, chunksize=DOWNLOAD_CHUNK)
        done = False
        while not done:
            _, done = _retry_call(downloader.next_chunk)


# ── EXTRACTORS ────────────────────────────────────────────────────────────────

def _pdf_sections(path: str, limit: int) -> list:
    import pypdfium2 as pdfium

    sections, total = [], 0
    pdf = pdfium.PdfDocument(path)
    try:
        for i in range(len(pdf)):
            page = pdf[i]
            try:
                textpage = page.get_textpage()
                try:
                    text = textpage.get_text_range()
                finally:
                    textpage.close()
            finally:
                page.close()
            if text:
                sections.append((("Page", i + 1), text))
                total += len(text)
            if total >= limit:
                break
    finally:
        pdf.close()
    return sections


_SLIDE_RE = re.compile(r"ppt/slides/slide(\d+)\.xml$")
_PARAGRAPH_RE = re.compile(r"<a:p[ >].*?</a:p>", re.DOTALL)
_RUN_TEXT_RE = re.compile(r"<a:t(?:\s[^>]*)?>(.*?)</a:t>", re.DOTALL)
_SLIDE_ID_RE = re.compile(r"<p:sldId\b[^>]*\br:id=\"([^\"]+)\"")
_REL_RE = re.compile(r"<Relationship\b[^>]*>")
_ATTR_RE = re.compile(r'(\w+)="([^"]*)"')


def _slide_order(zf: zipfile.ZipFile) -> list:
    """Slide XML files in the order the presentation shows them. File names
    (slide3.xml) don't always match that order once slides are moved, so
    presentation.xml is read; the file numbers are the fallback."""
    numbered = []
    for name in zf.namelist():
        m = _SLIDE_RE.match(name)
        if m:
            numbered.append((int(m.group(1)), name))
    by_number = [name for _, name in sorted(numbered)]
    try:
        pres = zf.read("ppt/presentation.xml").decode("utf-8", errors="replace")
        rels = zf.read("ppt/_rels/presentation.xml.rels").decode("utf-8", errors="replace")
        targets = {}
        for rel in _REL_RE.findall(rels):
            attrs = dict(_ATTR_RE.findall(rel))
            if "Id" in attrs and "Target" in attrs:
                target = attrs["Target"].lstrip("/")
                targets[attrs["Id"]] = target if target.startswith("ppt/") else f"ppt/{target}"
        ordered = [targets.get(rid) for rid in _SLIDE_ID_RE.findall(pres)]
        ordered = [name for name in ordered if name in set(by_number)]
        if ordered and set(ordered) == set(by_number):
            return ordered
    except (KeyError, ValueError):
        pass
    return by_number


def _pptx_sections(path: str, limit: int) -> list:
    """Slide text in presentation order, read from the XML only (no images/media)."""
    sections, total = [], 0
    with zipfile.ZipFile(path) as zf:
        for number, name in enumerate(_slide_order(zf), 1):
            xml = zf.read(name).decode("utf-8", errors="replace")
            lines = []
            for para in _PARAGRAPH_RE.findall(xml):
                line = "".join(unescape(t) for t in _RUN_TEXT_RE.findall(para)).strip()
                if line:
                    lines.append(line)
                    total += len(line) + 1
            if lines:
                sections.append((("Slide", number), "\n".join(lines)))
            if total >= limit:
                break
    return sections


_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _docx_sections(path: str, limit: int) -> list:
    """Paragraph text streamed from word/document.xml (no images loaded).
    Word files have no fixed pages, so the whole document is one section."""
    parts, total, current = [], 0, []
    with zipfile.ZipFile(path) as zf, zf.open("word/document.xml") as fh:
        for event, elem in ElementTree.iterparse(fh, events=("end",)):
            if elem.tag == f"{_W}t" and elem.text:
                current.append(elem.text)
            elif elem.tag == f"{_W}tab":
                current.append("\t")
            elif elem.tag == f"{_W}p":
                line = "".join(current).strip()
                current = []
                if line:
                    parts.append(line)
                    total += len(line) + 1
                elem.clear()
                if total >= limit:
                    break
    return [(None, "\n".join(parts))] if parts else []


def _xlsx_sections(path: str, limit: int) -> list:
    import openpyxl

    sections, total = [], 0
    wb = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        for sheet in wb.worksheets:
            lines = [f"[Sheet: {sheet.title}]"]
            for row in sheet.iter_rows(values_only=True):
                row_text = "\t".join(str(cell) for cell in row if cell is not None)
                if row_text.strip():
                    lines.append(row_text)
                    total += len(row_text) + 1
                if total >= limit:
                    break
            sections.append((f"Sheet: {sheet.title}", "\n".join(lines)))
            if total >= limit:
                break
    finally:
        wb.close()
    return sections
