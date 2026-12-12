"""
app/drive/legacy.py
───────────────────
Text from the older Microsoft Office formats (before 2007), which the main
readers can't open:

  • .ppt  — read directly in Python: the file's "PowerPoint Document" part is
            a list of records, and slide text sits in text records
            (TextCharsAtom = UTF-16, TextBytesAtom = Latin-1). Text inside a
            slide is kept under that slide's number; speaker notes and the
            slide outline are matched to slides by order. Master-slide
            placeholders ("Click to edit Master title style") are skipped.
  • .doc  — the free `antiword` program (or `catdoc` if that is what's there).
  • .xls  — the free `xls2csv` program (part of catdoc).

The GitHub sync workflow installs antiword and catdoc. Where they're missing,
.doc/.xls files count as unsupported (see available_kinds) and are read later,
once the tools are there.
"""

import shutil
import struct
import subprocess

import olefile

# PowerPoint record types (from Microsoft's [MS-PPT] specification)
DOCUMENT = 1000
SLIDE = 1006
NOTES = 1008
MAIN_MASTER = 1016
SLIDE_PERSIST_ATOM = 1011
TEXT_CHARS_ATOM = 4000
TEXT_BYTES_ATOM = 4008
SLIDE_LIST_WITH_TEXT = 4080
_CONTAINER_VERSION = 0xF

_PLACEHOLDER_STARTS = ("click to edit", "click to add", "*")


def _ppt_records(data: bytes, start: int, end: int, path: tuple, out: list) -> None:
    """Walks records depth-first, noting the containers each text record sits in."""
    pos = start
    while pos + 8 <= end:
        ver_inst, rtype, length = struct.unpack_from("<HHI", data, pos)
        body_start, body_end = pos + 8, min(pos + 8 + length, end)
        version, instance = ver_inst & 0x000F, ver_inst >> 4
        if version == _CONTAINER_VERSION:
            # the offset makes each container unique, so two slides never merge
            _ppt_records(data, body_start, body_end, path + ((rtype, instance, pos),), out)
        elif rtype in (TEXT_CHARS_ATOM, TEXT_BYTES_ATOM, SLIDE_PERSIST_ATOM):
            out.append((rtype, path, data[body_start:body_end]))
        if length == 0 and version != _CONTAINER_VERSION and rtype == 0:
            break
        pos = body_end


def _decode(rtype: int, raw: bytes) -> str:
    text = raw.decode("utf-16-le", errors="ignore") if rtype == TEXT_CHARS_ATOM else raw.decode("latin-1", errors="ignore")
    return text.replace("\r", "\n").replace("\x0b", "\n").strip()


def ppt_sections(path: str) -> list:
    """[("Slide 1", text), …] for an old-format PowerPoint file."""
    with olefile.OleFileIO(path) as ole:
        data = ole.openstream("PowerPoint Document").read()
    records: list = []
    _ppt_records(data, 0, len(data), (), records)

    slides: list = []          # text found inside each slide, in file order
    outline: list = []         # the slide outline (SlideListWithText), in slide order
    notes: list = []           # speaker notes, in order
    for rtype, path, raw in records:
        types = [p[0] for p in path]
        if MAIN_MASTER in types:
            continue
        if rtype == SLIDE_PERSIST_ATOM:
            if types and types[-1] == SLIDE_LIST_WITH_TEXT and path[-1][1] == 0:
                outline.append([])
            continue
        text = _decode(rtype, raw)
        if not text or text.lower().startswith(_PLACEHOLDER_STARTS):
            continue
        if SLIDE in types:
            _append_grouped(slides, path[:types.index(SLIDE) + 1], text)
        elif NOTES in types:
            _append_grouped(notes, path[:types.index(NOTES) + 1], text)
        elif SLIDE_LIST_WITH_TEXT in types and outline:
            outline[-1].append(text)

    count = max(len(slides), len(outline))
    sections = []
    for i in range(count):
        parts = []
        for group in (outline[i] if i < len(outline) else [],
                      slides[i][1] if i < len(slides) else [],
                      notes[i][1] if i < len(notes) else []):
            for t in group:
                if t not in parts:
                    parts.append(t)
        if parts:
            sections.append((f"Slide {i + 1}", "\n".join(parts)))
    return sections


def _append_grouped(groups: list, container: tuple, text: str) -> None:
    """Adds text to the current slide (or notes page), starting a new one
    whenever the enclosing container changes."""
    if not groups or groups[-1][0] != container:
        groups.append((container, []))
    groups[-1][1].append(text)


# ── .doc and .xls through small free programs ────────────────────────────────

def _run(cmd: list) -> str:
    out = subprocess.run(cmd, capture_output=True, timeout=120, check=True)
    return out.stdout.decode("utf-8", errors="replace")


def doc_sections(path: str) -> list:
    if shutil.which("antiword"):
        text = _run(["antiword", "-w", "0", path])
    else:
        text = _run(["catdoc", "-w", "-d", "utf-8", path])
    return [(None, text)]


def xls_sections(path: str) -> list:
    raw = _run(["xls2csv", "-d", "utf-8", path])
    return [(f"Sheet {i}", sheet) for i, sheet in enumerate(raw.split("\f"), 1) if sheet.strip()]


def available_kinds() -> set:
    """Which old formats this machine can read right now."""
    kinds = {"ppt"}
    if shutil.which("antiword") or shutil.which("catdoc"):
        kinds.add("doc")
    if shutil.which("xls2csv"):
        kinds.add("xls")
    return kinds
