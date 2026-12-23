"""
Shows what the assistant would read from each website, storing nothing:

    python -m app.web.preview            (or: … preview https://example.org)
"""

import json
import logging
import sys

from app.config import get_settings
from app.web.common import Site, host_of, load_sites
from app.web.reader import SiteReader


def main(argv: list) -> int:
    if argv == ["--list"]:              # for the workflow: one job per site
        print(json.dumps([s.url for s in load_sites(get_settings().websites_file)]))
        return 0
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stdout)
    sites = [Site(u, host_of(u)) for u in argv] or load_sites(get_settings().websites_file)
    bad = 0
    for site in sites:
        read = SiteReader(site).read()
        print(f"\n=== {site.label} — {site.url}: {len(read.pages)} pages with text, "
              f"{len(read.gone)} skipped, {len(read.failed)} unreachable {read.error}", flush=True)
        bad += bool(read.error or not read.pages)
        for p in read.pages:
            print(f"  [{p.kind}] {len(p.text):>6} characters  {p.title}  {p.url}")
            print(f"           {' / '.join(p.text.splitlines())[:700]}")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
