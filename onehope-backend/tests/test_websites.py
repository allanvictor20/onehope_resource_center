"""Reading the OneHope and Affect Destiny websites (app/web/) and using them in answers."""

from datetime import date

from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.chat import prepare_turn
from app.db.schema import chunks
from app.search.websites import prefers_websites
from app.sync.steps import after_sync
from app.web.common import WEB_FOLDER, Site, load_sites, split_web_pages
from app.web.export import document_name, document_text
from app.web.reader import Response, SiteReader, parse_html

SITE = Site("https://example.org/", "Example website")
BODY = "Affect Destiny works with churches in many countries to equip young people with Scripture. " * 3


def _html(title, body, links=""):
    return (f"<html><head><title>{title} - Example</title></head><body><nav>Menu Home About</nav>{links}"
            f"<main><h1>{title}</h1><p>{body}</p></main><footer>Copyright Example</footer></body></html>")


class FakeSite:
    """A website made of a dictionary: path → html, or (status, html)."""

    def __init__(self, pages, robots="User-agent: *\nDisallow: /secret/\nCrawl-delay: 3"):
        self.pages, self.robots, self.asked, self.slept = pages, robots, [], []

    def fetch(self, url):
        path = url.split("example.org", 1)[1] or "/"
        self.asked.append(path)
        if path == "/robots.txt":
            return Response(200, url, "text/plain", self.robots.encode())
        page = self.pages.get(path, (404, "not here"))
        if isinstance(page, Exception):
            raise page
        status, body = page if isinstance(page, tuple) else (200, page)
        ctype = "application/xml" if path.endswith(".xml") else "text/html"
        return Response(status, url, ctype, body.encode())

    def reader(self, site=SITE, **kw):
        return SiteReader(site, fetch=self.fetch, sleep=self.slept.append, **kw)


def _site():
    links = ('<a href="/kenya">Kenya</a><a href="/kenya/#top">Kenya</a><a href="https://other.org/x">Other</a>'
             '<a href="/privacy-policy">Privacy</a><a href="/secret/a">S</a><a href="/logo.png">L</a>')
    return FakeSite({
        "/": _html("Welcome", BODY + "Home facts.", links),
        "/kenya": _html("Kenya", BODY + "4,479 leaders trained in Kenya."),
        "/hidden": _html("Hidden", BODY + "Only the sitemap lists this."),
        "/sitemap.xml": "<urlset><url><loc>https://example.org/hidden</loc></url></urlset>",
    })


def test_site_list_file(tmp_path):
    f = tmp_path / "websites.txt"
    f.write_text("# note\n\nhttps://onehope.net/ | OneHope website\naffectdestiny.net\nhttps://www.onehope.net/x | again\nnot a site\n")
    assert load_sites(str(f)) == [Site("https://onehope.net/", "OneHope website"),
                                  Site("https://affectdestiny.net", "affectdestiny.net website")]


def test_the_real_site_list_is_valid():
    from app.config import BACKEND_DIR
    assert [s.host for s in load_sites(str(BACKEND_DIR / "websites.txt"))] == [
        "onehope.net", "affectdestiny.net", "affect-destiny-ug.lovable.app"]


def test_only_the_pages_own_text_is_kept():
    title, heading, lines, _ = parse_html(
        b"<title>T</title><body><header><a href='/'>Logo menu</a></header><div class='cookie-banner'>Accept</div>"
        b"<main><header><h1>Uganda</h1></header><p>Reached <b>552,632</b> <a href='/x'>young people</a>.</p>"
        b"<script>x()</script></main><footer>Foot</footer></body>")
    assert (title, heading) == ("T", "Uganda")
    assert lines == ["Uganda", "Reached 552,632 young people ."]


def test_reads_linked_and_listed_pages_politely():
    fake = _site()
    read = fake.reader().read()
    assert {p.url for p in read.pages} == {"https://example.org/", "https://example.org/kenya",
                                          "https://example.org/hidden"}
    assert {p.title for p in read.pages} == {"Home page", "Kenya",
                                            "Hidden"}
    assert not any("Menu" in p.text or "Copyright" in p.text for p in read.pages)
    assert "/secret/a" not in fake.asked and "/privacy-policy" not in fake.asked      # robots.txt; legal page
    assert set(fake.slept) == {3.0}                                                    # the pause the site asks for


def test_page_limit_reads_home_page_links_first():
    fake = _site()
    assert {p.title for p in fake.reader(max_pages=2).read().pages} == {
        "Home page", "Kenya"}


@pytest.mark.parametrize("question,websites", [
    ("What is Affect Destiny?", True), ("Tell me about OneHope", True),
    ("How many children has OneHope reached?", True), ("Who is the president of OneHope?", True),
    ("Which countries does Affect Destiny work in?", True), ("What are the six expressions?", True),
    ("How do I contact OneHope Uganda?", False), ("What is the contact email for OneHope Uganda?", True),
    ("Take me through the Mentorship Manual", False), ("What films do we have in Luganda?", False),
    ("Which form do I fill in when we hand out books?", False),
    ("Explain the value development scale for each of the expressions", False),
    ("Get me vision casting materials for pastors", False), ("What is 1for50?", False),
])
def test_which_questions_look_at_the_websites_first(question, websites):
    assert prefers_websites(question) is websites


DAY = date(2026, 12, 23)


def _add_website_document(services):
    figures = {"Uganda": "30,565,654", "Kenya": "32,166,988"}
    pages = [SimpleNamespace(title=c, url=f"https://example.org/{c.lower()}",
                             text=f"{c} facts.\n{n}\nYoung people reached\n" + "Churches serve families here. " * 30)
             for c, n in figures.items()]
    store = services.library.store
    store.upsert({"file_id": "webdoc", "name": document_name("Example website", DAY), "folder": WEB_FOLDER,
                  "drive_url": "https://docs.google.com/document/d/webdoc_123456789012345/edit",
                  "mime_type": "application/vnd.google-apps.document", "modified_time": "1", "status": "indexed",
                  "text": "\ufeff" + document_text("Example website", pages, DAY).replace("\n", "\r\n")})
    after_sync(store, True)
    services.library.refresh()
    return store


def test_website_documents_are_split_page_by_page(services):
    store = _add_website_document(services)
    with store.engine.connect() as conn:
        rows = conn.execute(select(chunks).where(chunks.c.file_id == "webdoc")).all()
    assert {r.location for r in rows} == {"Uganda", "Kenya"} == {r.title for r in rows}
    for r in rows:
        assert ("32,166,988" in r.text) <= (r.location == "Kenya")      # never under the wrong country
        assert ("30,565,654" in r.text) <= (r.location == "Uganda")
    assert store.refresh_chunk_titles() == 0                            # and the page titles stay
    assert split_web_pages("An ordinary document about web pages") == []


def test_answers_use_the_website_information_first(services):
    before = prepare_turn("How many young people has Kenya reached?", [], services.library)
    assert not any(WEB_FOLDER in s["folder"] for s in before.sources)   # nothing breaks before the folder exists
    _add_website_document(services)
    turn = prepare_turn("How many young people have been reached in Kenya?", [], services.library)
    assert turn.sources[0]["file_name"] == "Example website (read 23 Dec 2026)"
    assert "[From: Example website (read 23 Dec 2026)" in turn.context_block and "32,166,988" in turn.context_block


def test_clutter_is_left_out():
    fake = FakeSite({"/": _html("Home", BODY + "Home.", '<a href="/give-a">A</a><a href="/give-b">B</a>'
                                '<a href="/store/book">Book</a><a href="/files/2025-Form-990.pdf">Tax</a>'
                                '<a href="/we-thank-you/">T</a>'),
                     "/give-a": _html("Give", BODY + "Campaign."), "/give-b": _html("Give", BODY + "Campaign.")})
    read = fake.reader().read()
    assert [p.url for p in read.pages] == ["https://example.org/", "https://example.org/give-a"]
    assert not {"/store/book", "/files/2025-Form-990.pdf", "/we-thank-you/"} & set(fake.asked)


def test_figures_keep_their_labels_even_when_the_label_is_on_every_page():
    names = ["a", "b", "c", "d", "e", "f"]
    links = "".join(f'<a href="/{n}">{n}</a>' for n in names)

    def page(n, i):
        return (f"<title>{n}</title><body>{links}<main><h1>Page {n}</h1><p>U g a n d a</p><p>{BODY}{n}</p>"
                f"<p>Follow our journey</p><p>Keep in touch</p><p>{i},479</p><p>leaders trained</p></main></body>")
    fake = FakeSite({"/": page("home", 9), **{f"/{n}": page(n, i) for i, n in enumerate(names, 1)}})
    text = next(p.text for p in fake.reader().read().pages if p.url.endswith("/a"))
    assert "1,479\nleaders trained" in text
    assert "Follow our journey" not in text and "U g a n d a" not in text


def test_a_topic_question_is_not_taken_as_naming_a_website_document():
    from app.search.focus import named_document
    entry = {"file_name": "Affect Destiny Uganda website (read 23 Dec 2026)", "folder": WEB_FOLDER, "kind": "Google Doc"}
    assert named_document("How many young people has Affect Destiny reached in Uganda?", [entry]) is None


def test_a_page_the_question_names_comes_first():
    from app.search.websites import choose_pages
    p = lambda i, page: {"chunk_id": i, "file_name": "Site website", "location": page}
    web = [p(1, "Eastern Africa"), p(2, "Eastern Africa"), p(3, "About"), p(4, "Uganda"), p(5, "South Africa")]
    assert [x["chunk_id"] for x in choose_pages("How many reached in Uganda?", web)] == [4, 1, 3, 5]
    assert choose_pages("Who leads the work in South Africa?", web)[0]["chunk_id"] == 5
    web.append({"chunk_id": 6, "file_name": "Site website", "location": "Home page"})
    assert choose_pages("How many has Site reached?", web)[0]["chunk_id"] == 6
    assert choose_pages("How many has Site reached in Uganda?", web)[0]["chunk_id"] == 4
