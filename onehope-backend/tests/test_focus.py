"""Questions about one particular file get much more of that file (app/search/focus.py)."""

from app.chat import prepare_turn
from app.search.focus import is_overview, named_document, title_words


def _e(name, kind="document", unread=""):
    return {"file_name": name, "drive_url": "https://drive.google.com/file/d/x/view", "kind": kind, "unread": unread}


ENTRIES = [_e("Stewarding AI ET Slides.pdf"), _e("Mentorship Manual_Sept. 2017 (1).pdf"),
           _e("Affect Destiny EXTERNAL PDF.pdf"), _e("AffectDestinyStrategyINTERNAL.pdf"),
           _e("Catalyze.pdf"), _e("Jesus Film (Luganda).mp4", kind="video"),
           _e("CatalyzeExpressionVDSApril2025.pdf")]


def test_title_words_skip_file_types_dates_and_filler():
    assert title_words("Mentorship Manual_Sept. 2017 (1).pdf") == ["mentorship", "manual"]
    assert title_words("Stewarding AI ET Slides.pdf") == ["stewarding", "ai", "et", "slides"]


def test_a_question_naming_a_file_focuses_on_it():
    assert named_document("take me through the stewarding ai et slides", ENTRIES)["file_name"] == \
        "Stewarding AI ET Slides.pdf"
    assert named_document("What does the Mentorship Manual say about weekly meetings?", ENTRIES)["file_name"] \
        .startswith("Mentorship Manual")


def test_general_questions_do_not_focus():
    for q in ("What are the 5 Ds in Affect Destiny?", "Tell me about Catalyze", "What is mentorship",
              "Does OneHope have any materials on Artificial Intelligence",
              "Get me vision casting materials for Pastors", "What films do we have in Luganda?"):
        assert named_document(q, ENTRIES) is None, q


def test_files_without_readable_text_are_never_the_focus():
    entries = [_e("Stewarding AI ET Slides.pdf", unread="contents not read: the file is too large")]
    assert named_document("take me through the stewarding ai et slides", entries) is None


def test_two_different_files_that_fit_equally_well_are_not_guessed():
    entries = [_e("Lead Pillar Manual.pdf"), _e("Lead Pillar Manual.docx"), _e("Lead Pillar Slides.pptx")]
    assert named_document("lead pillar manual", entries)["file_name"].startswith("Lead Pillar Manual")
    assert named_document("lead pillar", entries) is None


def test_overview_or_specific_question():
    deck = _e("Stewarding AI ET Slides.pdf")
    assert is_overview("Please take me through the Stewarding AI ET slides", deck)
    assert is_overview("summarise the stewarding ai et slides", deck)
    assert not is_overview("what do the stewarding ai et slides say about children and screen time", deck)


def test_asking_about_one_file_gives_the_ai_more_of_it(services):
    general = prepare_turn("How does a mentor meet with young people?", [], services.library)
    focused = prepare_turn("Take me through the Mentorship Manual", [], services.library)
    from_manual = [c for c in focused.used_chunks if c["file_name"].endswith("Mentorship Manual.pdf")
                   or c["file_name"].endswith("Mentorship Manual (1).pdf")]
    assert focused.focus and "Mentorship Manual" in focused.focus
    assert len(from_manual) == len(focused.used_chunks) > 2           # more than the usual 2 per file
    assert general.focus is None
    assert "Section 0" in focused.used_chunks[0]["text"]               # an overview starts at the beginning


def test_titles_that_are_questions_are_not_file_references():
    entries = ENTRIES + [_e("02_What is 1for50.pdf"), _e("OneHope Africa Manual v 2.1 (1)-2.pdf")]
    assert named_document("What is 1for50?", entries) is None
    assert named_document("What is in the OneHope Africa Manual?", entries)["file_name"].startswith("OneHope Africa")
