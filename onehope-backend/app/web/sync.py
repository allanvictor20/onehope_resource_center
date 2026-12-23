"""
app/web/sync.py
───────────────
Keeps the website pages in the library up to date. The sync worker runs this
about once a day, or straight away when websites.txt changes.

A page is stored again only when its text changed. A page is removed only
when the site says it no longer exists (or the site leaves websites.txt) —
never because a website was down or slow that day.
"""

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable, Optional

from app.core.text import doc_key
from app.db.store import INDEXED, DocStore
from app.web.common import WEB_CHECKED_KEY, is_web_id, site_label
from app.web.reader import SiteReader

logger = logging.getLogger(__name__)

CHECK_EVERY = timedelta(hours=20)       # a little under a day, so it stays daily
RETRY_FAILED = timedelta(hours=6)
MIME = {"html": "text/html", "pdf": "application/pdf"}


@dataclass
class WebResult:
    added: int = 0
    updated: int = 0
    removed: int = 0
    unchanged: int = 0
    failed_sites: list = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return bool(self.added or self.updated or self.removed)


def site_list_marker(sites: list) -> str:
    return json.dumps([[s.url, s.label] for s in sites])


def is_due(sites: list, previous: dict, now: Optional[datetime] = None) -> bool:
    """previous: what the last run remembered ({"web_sites", "web_next"})."""
    if previous.get("web_sites", "[]") != site_list_marker(sites):
        return True                     # a site was added, renamed or removed
    if not sites:
        return False
    try:
        return (now or datetime.now(timezone.utc)) >= datetime.fromisoformat(previous["web_next"])
    except (KeyError, TypeError, ValueError):
        return True


def remember(sites: list, result: WebResult, now: Optional[datetime] = None) -> dict:
    now = now or datetime.now(timezone.utc)
    wait = RETRY_FAILED if result.failed_sites else CHECK_EVERY
    return {"web_sites": site_list_marker(sites), "web_next": (now + wait).isoformat()}


def stored_checked(store: DocStore) -> dict:
    try:
        value = json.loads(store.get_state(WEB_CHECKED_KEY) or "{}")
        return value if isinstance(value, dict) else {}
    except ValueError:
        return {}


def sync_websites(store: DocStore, sites: list, make_reader: Callable = SiteReader) -> WebResult:
    result = WebResult()
    stored = {fid: d for fid, d in store.snapshot().items() if is_web_id(fid)}
    checked = stored_checked(store)
    labels = {s.label for s in sites}

    # Pages of sites that are no longer listed.
    dropped = [fid for fid, d in stored.items() if site_label(d["folder"]) not in labels]
    result.removed += store.delete(dropped)
    checked = {label: when for label, when in checked.items() if label in labels}

    # The same document is often both on a website and in Drive. Keep the
    # Drive copy only, so an answer never quotes it twice.
    drive_titles = {doc_key(d["name"]) for fid, d in store.snapshot().items() if not is_web_id(fid)}

    for site in sites:
        logger.info(f"Reading {site.label} ({site.url})")
        mine = {fid: d for fid, d in stored.items() if site_label(d["folder"]) == site.label}
        read = make_reader(site).read([d["drive_url"] for d in mine.values()])
        if read.error or not read.pages:
            result.failed_sites.append(site.label)
            logger.warning(f"  {site.label}: {read.error or 'no readable pages'} — keeping what was read before")
            continue
        for page in read.pages:
            if page.kind == "pdf" and doc_key(page.title.rsplit(" | ", 1)[0]) in drive_titles:
                read.gone.add(page.file_id)
                continue
            old = mine.get(page.file_id)
            if old and (old["modified_time"], old["name"], old["status"]) == (page.version, page.title, INDEXED):
                result.unchanged += 1
                continue
            store.upsert({"file_id": page.file_id, "name": page.title, "folder": site.folder,
                          "drive_url": page.url, "mime_type": MIME[page.kind], "modified_time": page.version,
                          "size_bytes": page.size, "status": INDEXED, "text": page.text,
                          "sections": page.sections})
            if old:
                result.updated += 1
            else:
                result.added += 1
        result.removed += store.delete([fid for fid in mine if fid in read.gone])
        checked[site.label] = datetime.now(timezone.utc).isoformat()
        logger.info(f"  {site.label}: {len(read.pages)} pages with text, {len(read.failed)} could not be reached")

    store.set_state(WEB_CHECKED_KEY, json.dumps(checked))
    logger.info(f"Websites: +{result.added} new, {result.updated} updated, -{result.removed} removed, "
                f"{result.unchanged} unchanged" +
                (f"; could not read: {', '.join(result.failed_sites)}" if result.failed_sites else ""))
    return result
