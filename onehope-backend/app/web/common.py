"""
app/web/common.py
─────────────────
Information from the official websites is kept in Google Drive, in a folder
called "Website Information", as one document per website. People can read
and correct those documents like any other file; the ordinary Drive sync
picks up the change.

Each document is made of pages, each starting with a marker line:

    WEB PAGE: Uganda
    Address: https://affectdestiny.net/uganda
    …the page's text…

The markers let search treat every page separately, so a figure is always
tied to the page (country, region …) it came from.
"""

import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

WEB_FOLDER = "Website Information"
PAGE_MARKER = "WEB PAGE:"
_PAGE_START = re.compile(rf"^[ \t\ufeff]*{PAGE_MARKER}[ \t]*(.+?)[ \t\r]*$", re.M)


def split_web_pages(text: str) -> list:
    """[(page title, page text)] for a website document, [] for any other text."""
    starts = list(_PAGE_START.finditer(text or ""))
    ends = [m.start() for m in starts[1:]] + [len(text or "")]
    pages = [(m.group(1), text[m.end():end].strip()) for m, end in zip(starts, ends)]
    return [(title, body) for title, body in pages if body]


@dataclass(frozen=True)
class Site:
    url: str
    label: str

    @property
    def host(self) -> str:
        return host_of(self.url)


def host_of(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def load_sites(path: str) -> list:
    """The sites listed in websites.txt."""
    sites, seen = [], set()
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        url, _, label = (part.strip() for part in line.partition("|"))
        if "://" not in url:
            url = f"https://{url}"
        host = host_of(url)
        if urlsplit(url).scheme not in ("http", "https") or "." not in host or host in seen:
            continue
        seen.add(host)
        sites.append(Site(url=url, label=label or f"{host} website"))
    return sites
