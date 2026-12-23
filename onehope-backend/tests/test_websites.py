"""Reading the OneHope and Affect Destiny websites (app/web/) and using them in answers."""

import json
from datetime import datetime, timedelta, timezone

import pytest

from app.chat import prepare_turn
from app.core.text import searchable_title
from app.search.websites import prefers_websites
from app.sync import worker
from app.sync.steps import after_sync
from app.sync.watch import pending_changes
from app.web import sync as web_sync
from app.web.common import Site, WEB_CHECKED_KEY, is_web_id, load_sites, read_on, web_id
from app.web.reader import Response, SiteReader, parse_html
from app.web.sync import is_due, remember, sync_websites
from tests.conftest import make_settings
from tests.test_sync import LONG, FakeDrive, as_sections
from app.drive import sync as drive_sync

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
    assert load_sites("") == [] and load_sites(str(tmp_path / "none.txt")) == []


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
    assert {p.title for p in read.pages} == {"Home page | Example website", "Kenya | Example website",
                                            "Hidden | Example website"}
    assert not any("Menu" in p.text or "Copyright" in p.text for p in read.pages)
    assert "/secret/a" not in fake.asked and "/privacy-policy" not in fake.asked      # robots.txt; legal page
    assert set(fake.slept) == {3.0}                                                    # the pause the site asks for


def test_page_limit_reads_home_page_links_first():
    fake = _site()
    assert {p.title for p in fake.reader(max_pages=2).read().pages} == {
        "Home page | Example website", "Kenya | Example website"}


def test_sync_adds_updates_and_removes_only_what_is_really_gone(make_store):
    store, fake = make_store(), _site()
    assert sync_websites(store, [SITE], lambda s: fake.reader(s)).added == 3
    again = sync_websites(store, [SITE], lambda s: fake.reader(s))
    assert (again.changed, again.unchanged) == (False, 3)

    fake.pages["/kenya"] = _html("Kenya", BODY + "5,000 leaders trained in Kenya.")
    fake.pages["/hidden"] = (404, "gone")
    fake.pages["/sitemap.xml"] = (404, "")
    r = sync_websites(store, [SITE], lambda s: fake.reader(s))
    assert (r.added, r.updated, r.removed) == (0, 1, 1)
    assert any("5,000" in (d["text"] or "") for d in store.all_documents())

    # A slow page or a site that is down removes nothing.
    fake.pages["/kenya"] = RuntimeError("timeout")
    assert sync_websites(store, [SITE], lambda s: fake.reader(s)).removed == 0
    fake.pages["/"] = (503, "down")
    down = sync_websites(store, [SITE], lambda s: fake.reader(s))
    assert down.failed_sites == ["Example website"] and len(store.snapshot()) == 2

    assert sync_websites(store, [], None).removed == 2        # taken off the list
    assert store.snapshot() == {}


def test_when_websites_are_read():
    now = datetime(2026, 12, 23, tzinfo=timezone.utc)
    seen = remember([SITE], web_sync.WebResult(), now)
    assert is_due([SITE], {}, now)
    assert not is_due([SITE], seen, now + timedelta(hours=10))
    assert is_due([SITE], seen, now + timedelta(hours=21))
    assert is_due([SITE, Site("https://b.org", "B website")], seen, now)
    assert is_due([], seen, now) and not is_due([], {}, now)
    failed = remember([SITE], web_sync.WebResult(failed_sites=["Example website"]), now)
    assert is_due([SITE], failed, now + timedelta(hours=7))


def test_drive_sync_and_watcher_leave_website_pages_alone(make_store, monkeypatch):
    store, drive = make_store(), FakeDrive()
    monkeypatch.setattr(drive_sync, "extract_sections", as_sections(drive.extract))
    sync_websites(store, [SITE], lambda s: _site().reader(s))
    drive.add("a", "A.pdf", text=LONG)
    from tests.test_sync import sync
    assert sync(store, drive).removed == 0
    assert sum(is_web_id(f) for f in store.snapshot()) == 3
    known = store.metadata()
    drive_only = [k for k in known if not is_web_id(k["file_id"])]
    assert not any(pending_changes(drive_only, known).values())     # or it would start a sync every few minutes


def test_worker_reads_websites_daily_and_survives_failures(tmp_path, monkeypatch):
    drive = FakeDrive()
    monkeypatch.setattr(drive_sync, "extract_sections", as_sections(drive.extract))
    monkeypatch.setattr(worker, "get_drive_service", lambda *a: drive)
    drive.add("a", "A.pdf", text=LONG)
    listing = tmp_path / "websites.txt"
    listing.write_text("https://example.org/ | Example website")
    runs = []
    monkeypatch.setattr(worker, "sync_websites", lambda store, sites: runs.append(1) or web_sync.WebResult())
    state = tmp_path / "s.json"
    settings = make_settings(drive_folder_id="root", database_url=f"sqlite:///{tmp_path / 'w.db'}",
                             sync_state_file=str(state), websites_file=str(listing))
    assert worker.main([], settings=settings) == 0 and runs == [1]
    assert worker.main([], settings=settings) == 0 and runs == [1]            # not due, Drive unchanged
    drive.add("b", "B.pdf", text=LONG)
    assert worker.main([], settings=settings) == 0 and runs == [1]            # Drive changed, sites not due
    assert "web_next" in json.loads(state.read_text())

    def broken(store, sites):
        raise RuntimeError("no network")
    monkeypatch.setattr(worker, "sync_websites", broken)
    listing.write_text("https://example.org/ | Renamed website")
    assert worker.main([], settings=settings) == 0                            # the Drive sync still succeeds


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


def test_answers_use_the_website_first_and_say_when_it_was_read(services):
    store = services.library.store
    store.upsert({"file_id": web_id("example.org/facts"), "name": "Fast Facts | Example website",
                  "folder": SITE.folder, "drive_url": "https://example.org/facts", "mime_type": "text/html",
                  "modified_time": "h:1", "status": "indexed",
                  "text": "OneHope has reached more than 2 billion children in 160 languages. " * 5})
    store.set_state(WEB_CHECKED_KEY, json.dumps({"Example website": "2026-12-23T10:00:00+00:00"}))
    after_sync(store, True)
    services.library.refresh()
    turn = prepare_turn("How many children has OneHope reached?", [], services.library)
    assert turn.sources[0]["drive_url"] == "https://example.org/facts"
    assert turn.sources[0]["location"] == "read 23 Dec 2026"
    assert "[From: Fast Facts | Example website — read 23 Dec 2026]" in turn.context_block
    assert read_on({}, SITE.folder) == "" and read_on({"Example website": "x"}, SITE.folder) == ""


def test_site_name_does_not_count_as_a_page_title_word():
    assert searchable_title("Uganda | Affect Destiny website") == "Uganda"
    assert searchable_title("Plan | 2026.pdf") == "Plan | 2026"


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
