"""
Reads the websites in websites.txt and writes one text document per website,
ready to go in the "Website Information" folder in Drive:

    python -m app.web.export website-documents

Run by hand (or with the "Read websites" workflow) whenever the website
information should be refreshed. It touches neither Drive nor the database.
"""

import json
import logging
import sys
from datetime import date
from pathlib import Path

from app.config import BACKEND_DIR
from app.web.common import PAGE_MARKER, load_sites
from app.web.reader import SiteReader

SITES_FILE = str(BACKEND_DIR / "websites.txt")


def document_name(label: str, day: date) -> str:
    return f"{label} (read {day.day} {day:%b %Y})"


def document_text(label: str, pages: list, day: date) -> str:
    head = (f"{label}\nCopied from the public website on {day.day} {day:%B %Y}. You can correct this document; the "
            f"assistant uses the change after the next sync. Keep the lines that start with \"{PAGE_MARKER[:-1]}\".\n")
    return head + "".join(f"\n\n{PAGE_MARKER} {p.title}\nAddress: {p.url}\n{p.text.strip()}\n" for p in pages)


def main(argv: list) -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stdout)
    sites = load_sites(SITES_FILE)
    if argv[:1] == ["--list"]:              # for the workflow: one job per site
        print(json.dumps([s.host for s in sites]))
        return 0
    out = Path(argv[0] if argv else "website-documents")
    only = [a for a in argv[1:] if a != "--print"]
    out.mkdir(parents=True, exist_ok=True)
    today, bad = date.today(), 0
    for site in sites:
        if only and site.host not in only:
            continue
        read = SiteReader(site).read()
        print(f"{site.label}: {len(read.pages)} pages, not reachable: {read.failed or 'none'} {read.error}", flush=True)
        for p in read.pages:
            print(f"  [{p.kind}] {len(p.text):>6} characters  {p.title}  {p.url}")
        if read.error or not read.pages:
            bad += 1
            continue
        path = out / f"{document_name(site.label, today)}.txt"
        text = document_text(site.label, read.pages, today)
        path.write_text(text, encoding="utf-8")
        if "--print" in argv:               # also readable in the workflow's log
            print(f"<<<<< {path.name}\n{text}\n>>>>>", flush=True)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
