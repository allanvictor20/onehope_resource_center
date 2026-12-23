"""
app/web/reader.py
─────────────────
Reads the public pages of one website.

  • Starts at the home page and follows links on the same site, then the
    site's own list of pages (its sitemap), up to a page limit. Pages linked
    from the home page come first because they matter most.
  • Obeys the site's robots.txt: skips what it disallows and waits as long
    between pages as it asks.
  • Keeps only the page's own text: menus, footers, forms, cookie notices, and
    any line repeated on most of the site's pages are dropped.
  • PDFs linked from the pages are read too.

See what it gets from every site, without storing anything:
    python -m app.web.preview
"""

import hashlib
import logging
import os
import re
import tempfile
import time
from collections import Counter, deque
from dataclasses import dataclass, field
from typing import Callable, Optional
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

import requests
from bs4 import BeautifulSoup

from app.web.common import Site, host_of, web_id

logger = logging.getLogger(__name__)

USER_AGENT = "OneHopeResourceCentre/1.0 (+https://github.com/allanvictor20/onehope_resource_center)"
MAX_PAGES = 70
MAX_PDFS = 15
MAX_HTML_BYTES = 5 * 1024 * 1024
MAX_PDF_BYTES = 60 * 1024 * 1024
MIN_PAGE_CHARS = 100
TIMEOUT = 30
MIN_DELAY, MAX_DELAY = 1.0, 15.0
REPEATED_SHARE = 0.6            # a line on this share of pages is menu/footer text
REPEATED_MIN_PAGES = 5

_SKIP_EXTENSIONS = re.compile(
    r"\.(jpe?g|png|gif|webp|svg|avif|ico|css|js|json|xml|mp4|mp3|mov|webm|zip|docx?|pptx?|xlsx?|woff2?|ics)$", re.I)
# Legal, shop, account and listing pages, and translations of the English pages.
_SKIP_PATHS = re.compile(
    r"/(privacy[^/]*|terms[^/]*|cookie[^/]*|cart|checkout|my-account|account|login|user|admin|wp-json|wp-admin|"
    r"wp-login[^/]*|feed|tag|category|author|search|store|shop|donate|newsletter[^/]*|(we-?)?thank-?you[^/]*|cdn-cgi|"
    r"fr|es|pt|sw|ar|de)(/|$)", re.I)


@dataclass
class Page:
    file_id: str
    url: str
    title: str
    kind: str                       # "html" or "pdf"
    sections: list                  # [(label, text), …]
    version: str = ""               # changes when the content does
    size: Optional[int] = None

    @property
    def text(self) -> str:
        return "\n".join(t for _, t in self.sections)


@dataclass
class SiteRead:
    site: Site
    pages: list = field(default_factory=list)
    gone: set = field(default_factory=set)       # ids of pages that no longer exist or hold no text
    failed: list = field(default_factory=list)   # addresses that couldn't be reached this time
    error: str = ""


@dataclass
class Response:
    status: int
    url: str
    content_type: str
    body: bytes


# Tax returns: hundreds of pages of accounting terms that would swamp the search.
_SKIP_PDFS = re.compile(r"form[^/]*990|990[^/]*form|\b990\b", re.I)


def fetch(url: str) -> Response:
    """Downloads one address, stopping at a size limit."""
    with requests.get(url, headers={"User-Agent": USER_AGENT, "Accept-Language": "en"},
                      timeout=TIMEOUT, stream=True) as r:
        ctype = r.headers.get("Content-Type", "").lower()
        limit = MAX_PDF_BYTES if "pdf" in ctype else MAX_HTML_BYTES
        body = bytearray()
        for block in r.iter_content(64 * 1024):
            body += block
            if len(body) > limit:
                raise ValueError(f"larger than {limit // (1024 * 1024)} MB")
        return Response(r.status_code, r.url, ctype, bytes(body))


def clean_url(url: str) -> str:
    """The address without #fragment; "" for ones that aren't plain pages."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or parts.query:
        return ""
    return urlunsplit((parts.scheme, parts.netloc.lower(), parts.path or "/", "", ""))


def page_key(url: str) -> str:
    """The same page reached as http/https, with/without www or a final slash."""
    return host_of(url) + unquote(urlsplit(url).path).rstrip("/")


def _is_pdf(url: str) -> bool:
    return urlsplit(url).path.lower().endswith(".pdf")


def _wanted(url: str, site: Site) -> bool:
    path = urlsplit(url).path
    return bool(url) and host_of(url) == site.host and (
        (_is_pdf(url) and not _SKIP_PDFS.search(path)) or not (
            _is_pdf(url) or _SKIP_EXTENSIONS.search(path) or _SKIP_PATHS.search(path)))


def _lines(text: str) -> list:
    return [line for line in (" ".join(raw.split()) for raw in text.splitlines()) if line]


def parse_html(body: bytes) -> tuple:
    """(title, first heading, text lines, [(link, link text)])"""
    soup = BeautifulSoup(body, "html.parser")
    links = [(a["href"], " ".join(a.get_text(" ").split())) for a in soup.find_all("a", href=True)]
    title = " ".join(soup.title.get_text().split()) if soup.title else ""
    for tag in soup(["script", "style", "noscript", "template", "svg", "iframe", "form", "nav", "footer", "button"]):
        tag.decompose()
    for tag in soup.find_all("header"):
        if tag.find_parent(["main", "article"]) is None and tag.find("h1") is None:
            tag.decompose()
    for tag in soup.find_all(attrs={"class": re.compile(r"cookie|cmplz|consent|skip-link|breadcrumb", re.I)}):
        if tag.name not in ("html", "body", "main"):
            tag.decompose()
    h1 = soup.find("h1")
    heading = " ".join(h1.get_text(" ").split()) if h1 else ""
    # Line breaks only around block elements, so "552,632 <b>reached</b>"
    # and sentences containing links stay on one line.
    for tag in soup.find_all(["p", "div", "section", "article", "li", "ul", "ol", "br", "tr", "table",
                              "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "header", "main", "dt", "dd"]):
        tag.insert_before("\n")
        tag.insert_after("\n")
    for tag in soup.find_all(["span", "strong", "a", "td", "th"]):
        tag.insert_after(" ")
    lines = []
    for line in _lines((soup.body or soup).get_text()):
        if not lines or lines[-1] != line:
            lines.append(line)
    return title, heading, lines, links


_FIGURE = re.compile(r"^[^A-Za-z]{0,3}\d[\d.,\s]*[^A-Za-z]{0,3}[KMB]?\+?$")       # "552,632,940", "35+", "2.1M"
_SPACED_OUT = re.compile(r"^(\S ){3,}\S$")                                      # "U g a n d a" (animated titles)


def _without_repeated(lines: list, repeated: set) -> list:
    """Drops menu text, but keeps a repeated line next to a figure: it is that
    figure's label ("leaders trained"), and a number without one misleads."""
    lines = [line for line in lines if not _SPACED_OUT.match(line)]
    out = []
    for i, line in enumerate(lines):
        beside = lines[max(0, i - 1):i] + lines[i + 1:i + 2]
        if line not in repeated or _FIGURE.match(line) or any(_FIGURE.match(b) for b in beside):
            out.append(line)
    return out


def _short_title(title: str) -> str:
    """"Fast Facts - OneHope" → "Fast Facts"."""
    return re.split(r"\s+[|–—•·-]\s+", title)[0].strip()


class SiteReader:
    def __init__(self, site: Site, fetch: Callable[[str], Response] = fetch,
                 sleep: Callable[[float], None] = time.sleep, max_pages: int = MAX_PAGES):
        self.site = site
        self._fetch, self._sleep = fetch, sleep
        self.max_pages = max_pages
        self.delay = MIN_DELAY
        self.robots = RobotFileParser()
        self.sitemaps: list = []

    def _get(self, url: str) -> Response:
        self._sleep(self.delay)
        return self._fetch(url)

    def _read_robots(self) -> None:
        root = f"{urlsplit(self.site.url).scheme}://{urlsplit(self.site.url).netloc}"
        r = self._fetch(f"{root}/robots.txt")
        if r.status >= 500:
            raise RuntimeError(f"robots.txt answered {r.status}")
        text = r.body.decode("utf-8", errors="replace") if r.status == 200 and "html" not in r.content_type else ""
        self.robots.parse(text.splitlines())
        asked = self.robots.crawl_delay(USER_AGENT)
        self.delay = min(max(MIN_DELAY, float(asked or 0)), MAX_DELAY)
        self.sitemaps = [u for u in (self.robots.site_maps() or []) if host_of(u) == self.site.host] \
            or [f"{root}/sitemap.xml"]

    def _allowed(self, url: str) -> bool:
        return self.robots.can_fetch(USER_AGENT, url)

    def _sitemap_urls(self) -> list:
        """Every page the site lists, most recently changed first."""
        found, queue, reads = {}, deque(self.sitemaps), 0
        while queue and reads < 8:
            reads += 1
            try:
                r = self._get(queue.popleft())
            except Exception:
                continue
            if r.status != 200:
                continue
            xml = r.body.decode("utf-8", errors="replace")
            for block in re.findall(r"<(?:url|sitemap)>(.*?)</(?:url|sitemap)>", xml, re.S):
                loc = re.search(r"<loc>\s*(?:<!\[CDATA\[)?\s*(.*?)\s*(?:\]\]>)?\s*</loc>", block, re.S)
                if not loc:
                    continue
                url = loc.group(1).replace("&amp;", "&")
                if "<sitemapindex" in xml:
                    if not re.search(r"category|tag|author|product", url, re.I):
                        queue.append(url)
                    continue
                when = re.search(r"<lastmod>\s*(.*?)\s*</lastmod>", block, re.S)
                found[url] = when.group(1) if when else ""
        return sorted(found, key=lambda u: found[u], reverse=True)

    def read(self, known_urls: Optional[list] = None) -> SiteRead:
        """known_urls: pages stored earlier, so ones no longer linked are
        checked too and removed if they are really gone."""
        out = SiteRead(self.site)
        try:
            self._read_robots()
        except Exception as e:
            out.error = f"could not reach the site: {e}"
            return out

        queue: deque = deque()
        queued: set = set()
        names: dict = {}            # PDF address → the text of the link to it

        def add(url: str, text: str = "") -> None:
            url = clean_url(url)
            if not _wanted(url, self.site):
                return
            key = page_key(url)
            if _is_pdf(url) and text:
                names.setdefault(key, text)
            if key not in queued:
                queued.add(key)
                queue.append(url)

        add(self.site.url)
        seen: set = set()           # pages read, after redirects
        raw: list = []              # (url, title, heading, lines, size)
        pages = pdfs = 0
        first = True
        while queue:
            url = queue.popleft()
            pdf = _is_pdf(url)
            if (pdf and pdfs >= MAX_PDFS) or (not pdf and pages >= self.max_pages):
                continue
            if not self._allowed(url):
                out.gone.add(web_id(page_key(url)))
                continue
            if pdf:
                pdfs += 1
            else:
                pages += 1
            try:
                r = self._get(url)
                if r.status in (429,) or r.status >= 500:
                    raise RuntimeError(f"answered {r.status}")
            except Exception as e:
                out.failed.append(url)
                logger.warning(f"  could not read {url}: {str(e)[:150]}")
                if first:
                    out.error = f"home page: {str(e)[:150]}"
                    return out
                continue
            key = page_key(r.url)
            if key != page_key(url):
                out.gone.add(web_id(page_key(url)))     # it now redirects
            if r.status != 200 or host_of(r.url) != self.site.host or key in seen \
                    or not _wanted(clean_url(r.url), self.site):
                if key not in seen:
                    out.gone.add(web_id(page_key(url)))
                if first:
                    out.error = f"home page answered {r.status} at {r.url}"
                    return out
                continue
            seen.add(key)
            queued.add(key)

            if "pdf" in r.content_type or r.body[:5] == b"%PDF-":
                page = self._pdf_page(r, names.get(page_key(url), ""))
                if page:
                    out.pages.append(page)
                else:
                    out.gone.add(web_id(key))
            elif "html" in r.content_type:
                title, heading, lines, links = parse_html(r.body)
                raw.append((clean_url(r.url), title, heading, lines, len(r.body)))
                for href, text in links:
                    add(urljoin(r.url, href), text)
            if first:
                first = False
                for u in known_urls or []:
                    add(u)
                for u in self._sitemap_urls():
                    add(u)

        self._finish_html(raw, out)
        # A PDF named like a page ("Fast Facts") goes by its file name instead.
        page_titles = {p.title for p in out.pages if p.kind == "html"}
        for p in out.pages:
            if p.kind == "pdf" and p.title in page_titles:
                p.title = _title(_name_from_file(p.url), self.site)
        kept = {p.file_id for p in out.pages}
        out.gone -= kept
        return out

    def _pdf_page(self, r: Response, link_text: str) -> Optional[Page]:
        from app.drive.reader import extract_sections_from_path
        fd, path = tempfile.mkstemp(suffix=".pdf")
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(r.body)
            sections = extract_sections_from_path(path, "pdf")
        except Exception as e:
            logger.warning(f"  could not read the PDF {r.url}: {str(e)[:150]}")
            return None
        finally:
            os.unlink(path)
        if len("".join(t for _, t in sections).strip()) < MIN_PAGE_CHARS:
            return None
        # "Download" and "Click here" say nothing; the file's own name does.
        name = link_text if len(link_text.split()) >= 2 and len(link_text) <= 90 \
            and not re.search(r"\b(download|click|here|read more|learn more)\b", link_text, re.I) else _name_from_file(r.url)
        return Page(web_id(page_key(r.url)), clean_url(r.url), _title(name, self.site), "pdf", sections,
                    "h:" + hashlib.sha256(r.body).hexdigest()[:32], len(r.body))

    def _finish_html(self, raw: list, out: SiteRead) -> None:
        repeated = set()
        if len(raw) >= REPEATED_MIN_PAGES:
            counts = Counter(line for _, _, _, lines, _ in raw for line in set(lines))
            repeated = {line for line, n in counts.items() if n >= REPEATED_SHARE * len(raw)}
        # Campaign pages are often copies of one another: keep the first.
        texts: set = set()
        titles = Counter(_short_title(t) for _, t, _, _, _ in raw)
        for url, title, heading, lines, size in raw:
            file_id = web_id(page_key(url))
            path = urlsplit(url).path.strip("/")
            name = _short_title(title)
            if not path:
                name = "Home page"
            elif not name or titles[name] > 1:      # the same title on every page
                name = heading if 0 < len(heading) <= 90 else path.rsplit("/", 1)[-1].replace("-", " ").title()
            text = "\n".join(_without_repeated(lines, repeated))
            if len(text) < MIN_PAGE_CHARS or text in texts:
                out.gone.add(file_id)
                continue
            texts.add(text)
            full = _title(name, self.site)
            version = "h:" + hashlib.sha256(f"{full}\n{text}".encode("utf-8")).hexdigest()[:32]
            out.pages.append(Page(file_id, url, full, "html", [(None, text)], version, size))


def _name_from_file(url: str) -> str:
    """".../Fast-Facts-2026-FINAL.pdf" → "Fast Facts 2026 FINAL"."""
    stem = re.sub(r"\.pdf$", "", unquote(urlsplit(url).path.rsplit("/", 1)[-1]), flags=re.I)
    name = " ".join(re.sub(r"[-_]+", " ", stem).split())
    return name[:1].upper() + name[1:]


def _title(name: str, site: Site) -> str:
    return f"{name.replace('|', '-').strip()} | {site.label}"
