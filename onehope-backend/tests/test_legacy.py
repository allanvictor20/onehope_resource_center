"""Old Office formats (app/drive/legacy.py) and plain text files."""

import struct

from app.drive import legacy, reader


def _rec(rtype, body=b"", container=False, instance=0):
    ver = 0xF if container else 0
    return struct.pack("<HHI", ver | (instance << 4), rtype, len(body)) + body


def _chars(text):
    return _rec(legacy.TEXT_CHARS_ATOM, text.encode("utf-16-le"))


def _bytes(text):
    return _rec(legacy.TEXT_BYTES_ATOM, text.encode("latin-1"))


def _fake_ppt(monkeypatch, stream: bytes):
    class FakeOle:
        def __init__(self, path):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def openstream(self, name):
            assert name == "PowerPoint Document"

            class S:
                def read(self_inner):
                    return stream
            return S()
    monkeypatch.setattr(legacy.olefile, "OleFileIO", FakeOle)


def test_old_powerpoint_text_is_read_slide_by_slide(monkeypatch):
    master = _rec(legacy.MAIN_MASTER, _bytes("Click to edit Master title style"), container=True)
    slide1 = _rec(legacy.SLIDE, _bytes("Qualities of Effective Teachers") + _chars("Let my teaching fall like rain"),
                  container=True)
    slide2 = _rec(legacy.SLIDE, _bytes("Propositions of quality teaching"), container=True)
    notes1 = _rec(legacy.NOTES, _chars("Speaker notes for slide one"), container=True)
    _fake_ppt(monkeypatch, master + slide1 + slide2 + notes1)

    sections = legacy.ppt_sections("deck.ppt")
    assert sections == [
        ("Slide 1", "Qualities of Effective Teachers\nLet my teaching fall like rain\nSpeaker notes for slide one"),
        ("Slide 2", "Propositions of quality teaching"),
    ]


def test_old_powerpoint_outline_text_counts_too(monkeypatch):
    persist = _rec(legacy.SLIDE_PERSIST_ATOM, b"\0" * 20)
    outline = _rec(legacy.SLIDE_LIST_WITH_TEXT, persist + _bytes("Vision Casting") + persist + _bytes("Next steps"),
                   container=True)
    _fake_ppt(monkeypatch, _rec(legacy.DOCUMENT, outline, container=True))
    assert legacy.ppt_sections("deck.ppt") == [("Slide 1", "Vision Casting"), ("Slide 2", "Next steps")]


def test_old_word_and_excel_only_count_as_readable_with_their_programs(monkeypatch):
    monkeypatch.setattr(legacy.shutil, "which", lambda name: None)
    assert reader.is_extractable("application/vnd.ms-powerpoint")       # read in Python
    assert not reader.is_extractable("application/msword")
    assert not reader.is_extractable("application/vnd.ms-excel")
    monkeypatch.setattr(legacy.shutil, "which", lambda name: f"/usr/bin/{name}")
    assert reader.is_extractable("application/msword") and reader.is_extractable("application/vnd.ms-excel")


def test_csv_and_text_files_are_read(tmp_path):
    p = tmp_path / "dist.csv"
    p.write_text("DATE,NAME,DISTRICT\n02/05/2025,GOD'S GRACE NUR P/S,Kakumiro\n", encoding="utf-8")
    sections = reader.extract_sections_from_path(str(p), "csv")
    assert "Kakumiro" in sections[0][1]
    assert reader.is_extractable("text/csv") and reader.is_extractable("text/plain")
