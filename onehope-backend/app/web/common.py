"""
app/web/common.py
─────────────────
How website pages are told apart from Drive files. Both live in the same
documents table; a website page has:
  • file_id  "web-…"
  • name     "Page title | Site name"        ("Uganda | Affect Destiny website")
  • folder   "Website pages / Site name"
"""

import hashlib
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

WEB_ID_PREFIX = "web-"
WEB_FOLDER = "Website pages"
WEB_CHECKED_KEY = "websites_checked"     # sync_state: {"Site name": "2026-12-23T…"}


@dataclass(frozen=True)
class Site:
    url: str
    label: str

    @property
    def host(self) -> str:
        return host_of(self.url)

    @property
    def folder(self) -> str:
        return f"{WEB_FOLDER} / {self.label}"


def host_of(url: str) -> str:
    host = (urlsplit(url).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def is_web_id(file_id: Optional[str]) -> bool:
    return (file_id or "").startswith(WEB_ID_PREFIX)


def web_id(page_key: str) -> str:
    return WEB_ID_PREFIX + hashlib.sha1(page_key.encode("utf-8")).hexdigest()[:24]


def site_label(folder: Optional[str]) -> Optional[str]:
    """The site a stored page belongs to, or None for a Drive file."""
    start = f"{WEB_FOLDER} / "
    return folder[len(start):] if (folder or "").startswith(start) else None


def load_sites(path: str) -> list:
    """The sites listed in websites.txt. A missing file means no websites."""
    if not path or not Path(path).is_file():
        return []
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
        label = label or host
        if not label.lower().endswith("website"):
            label += " website"         # page titles rely on this ending
        sites.append(Site(url=url, label=label))
    return sites


def read_on(checked: dict, folder: Optional[str]) -> str:
    """"read 23 Dec 2026" for a website page's folder, or ""."""
    raw = checked.get(site_label(folder) or "")
    if not raw:
        return ""
    try:
        d = datetime.fromisoformat(raw)
    except ValueError:
        return ""
    return f"read {d.day} {d:%b %Y}"
