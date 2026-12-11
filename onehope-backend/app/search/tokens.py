"""
app/search/tokens.py
────────────────────
Turning text into search words: lower-case, accents removed, stop words
dropped. Shared by the passage index, the catalogue and the typo corrector.
"""

import re
import unicodedata

_TOKEN_RE = re.compile(r"(?u)\b\w\w+\b")

STOP_WORDS = frozenset("""
a about above after again against all almost also am among an and any are aren't as at be because been
before being below between both but by can cannot could couldn't did didn't do does doesn't doing don't
down during each either else ever every few for from further get got had hadn't has hasn't have haven't
having he her here hers herself him himself his how however i if in into is isn't it its itself just
least less let like many may me might more most much must my myself neither no nor not now of off often
on once only or other our ours ourselves out over own per perhaps rather same shall she should shouldn't
since so some such than that the their theirs them themselves then there these they this those though
through thus to too under until up upon us very was wasn't we were weren't what when where whether which
while who whom whose why will with within without would wouldn't yet you your yours yourself yourselves
""".split())


def _strip_accents(text: str) -> str:
    if text.isascii():
        return text
    return "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c))


def tokenize(text: str) -> list:
    """Lower-cased words of 2+ characters, accents removed, stop words dropped."""
    return [t for t in _TOKEN_RE.findall(_strip_accents(text.lower())) if t not in STOP_WORDS]
