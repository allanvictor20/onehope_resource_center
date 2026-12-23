"""
app/search/websites.py
──────────────────────
Which questions should look at the website information first (the documents in
Drive's "Website Information" folder, copied from the official websites).

Things that change — figures, leaders, where OneHope works, news, contact
details, what an initiative is — are most up to date on the websites. How to
run a programme, lessons, manuals and forms are only in the Drive files. So a
question of the first sort gets up to WEB_FIRST website passages before the
ordinary results; every other question is searched as usual, where a website
page can still win on merit.
"""

import re

WEB_FIRST = 3
WEB_CANDIDATES = 80

_CHANGES = re.compile(
    r"\b(how many|number of|statistics?|stats|figures?|facts|reached|so far|current(ly)?|latest|recent(ly)?|"
    r"nowadays|today|this year|news|updates?|"
    r"leaders?hip|directors?|founders?|founded|president|ceo|who (is|are|leads?|runs?|heads?)|"
    r"countr(y|ies)|regions?|where (does|do|is|are)|contacts?|phone|e-?mail|address|offices?|"
    r"websites?|web ?sites?|online|mission|initiatives?|internships?|lumi[eè]re|rooted|cultivate|"
    r"commitment|covenant)\b", re.I)
_ABOUT = re.compile(
    r"\b(what('?s| is| are| does)|who (is|are)|(tell|teach) me( more)? about|explain|describe|about)\s+"
    r"(the\s+)?(one ?hope|affect destiny)( uganda| africa| network)?\s*(do|about)?\s*[?.!]*\s*$", re.I)
_SIX = re.compile(r"\b(what|which|name|list|explain|tell)\b.*\bexpressions?\b", re.I)
# Asking for a file, or how to do something: the Drive library is the place.
_LIBRARY = re.compile(
    r"\b(curricul(um|a)|manuals?|guides?|handbooks?|workbooks?|forms?|documents?|pdfs?|booklets?|"
    r"lessons?|slides?|presentations?|materials?|resources?|films?|movies?|videos?|scale|vds|"
    r"train(ing)?|history|how (do|can|should|to))\b", re.I)


def prefers_websites(query: str) -> bool:
    if _ABOUT.search(query):
        return True
    if _LIBRARY.search(query):
        return False
    return bool(_CHANGES.search(query) or _SIX.search(query))


def _words(text: str) -> set:
    return set(re.findall(r"\w+", (text or "").lower()))


def choose_pages(query: str, web: list) -> list:
    """The best passage of each page, with a page the question names ("Uganda",
    "South Sudan", "Fast Facts") first, then the home page of a site it names."""
    asked, best = _words(query), {}
    for passage in web:
        best.setdefault((passage["file_name"], passage.get("location")), passage)
    def priority(passage: dict) -> int:
        title = _words(passage.get("location"))
        if title <= asked and title - {"about", "home", "page", "affect", "destiny"}:
            return 2
        # A question about the organisation itself ("How many has Affect
        # Destiny reached?"): its home page has the totals and contacts.
        site = _words(passage["file_name"].split(" website")[0])
        if title == {"home", "page"} and (site <= asked or "uganda" in site & asked):
            return 1
        return 0

    return sorted(best.values(), key=priority, reverse=True)    # stable: otherwise best first


def websites_first(web: list, general: list, limit: int) -> list:
    """Up to WEB_FIRST website passages, then the ordinary results, without
    repeating a passage."""
    out, seen = [], set()
    for passage in web[:WEB_FIRST] + general:
        if passage["chunk_id"] not in seen and len(out) < limit:
            seen.add(passage["chunk_id"])
            out.append(passage)
    return out
