"""
scripts/evaluate_search.py
──────────────────────────
Measures how well search finds the right resource, so a change to search can
be judged by numbers instead of by feel.

Write real staff questions in a CSV file with two columns:

    question,expected
    What movies does OneHope have?,GodMan|Lumo
    How often do mentors meet?,Mentorship Manual

"expected" is part of the file name that should come back (several
alternatives separated by |). Any other columns (a note, say) are ignored.
Then, from onehope-backend/:

    python -m scripts.evaluate_search eval/questions.csv
    python -m scripts.evaluate_search eval/questions.csv --compare

It uses the same settings as the server (.env or environment variables), so
with DATABASE_URL set it tests the real library. For each question it looks
at the source links the user would see and reports:

    found in top 1 / top 3 / top 6   how often the right file was there
    mean reciprocal rank (MRR)       1.0 if always first, 0.5 if always second…

Questions whose expected file doesn't exist in the library at all are listed
separately (the test row needs fixing, not search) and left out of the scores.

--compare (with EMBEDDINGS=local) scores every question twice — keyword
search only, then keyword + meaning search — and shows where they differ.
"""

import csv
import sys
from dataclasses import dataclass, field
from typing import Optional

from app.chat import prepare_turn
from app.core.text import display_name

TOP_KS = (1, 3, 6)


@dataclass
class Report:
    total: int = 0
    hits: dict = field(default_factory=lambda: {k: 0 for k in TOP_KS})
    reciprocal_ranks: list = field(default_factory=list)
    misses: list = field(default_factory=list)
    not_in_library: list = field(default_factory=list)
    ranks: dict = field(default_factory=dict)        # question → rank (None = not found)
    top: dict = field(default_factory=dict)          # question → [(file name, why chosen)] top 3
    focused: dict = field(default_factory=dict)      # question → the one file it named (app/search/focus.py)

    @property
    def mrr(self) -> float:
        return sum(self.reciprocal_ranks) / len(self.reciprocal_ranks) if self.reciprocal_ranks else 0.0

    def score_lines(self) -> list:
        lines = [f"Questions scored: {self.total}"]
        for k, n in self.hits.items():
            pct = 100 * n / self.total if self.total else 0
            lines.append(f"Found in top {k}: {n}/{self.total} ({pct:.0f}%)")
        lines.append(f"Mean reciprocal rank: {self.mrr:.2f}")
        return lines

    def summary(self) -> str:
        lines = self.score_lines()
        if self.misses:
            lines.append("\nNot found:")
            lines += [f"  - {q}  (expected: {e}; got: {', '.join(got[:3]) or 'nothing'})"
                      for q, e, got in self.misses]
        if self.focused:
            lines.append("\nQuestions treated as naming one file (the AI gets more of that file):")
            lines += [f"  - {q}  → {f}" for q, f in self.focused.items()]
        if self.not_in_library:
            lines.append("\nExpected file isn't in the library (fix these rows; not scored):")
            lines += [f"  - {q}  (expected: {e})" for q, e in self.not_in_library]
        return "\n".join(lines)


def load_questions(path: str) -> list:
    with open(path, newline="", encoding="utf-8-sig") as fh:
        rows = [r for r in csv.DictReader(fh) if (r.get("question") or "").strip()]
    return [(r["question"].strip(), [e.strip().lower() for e in (r.get("expected") or "").split("|") if e.strip()])
            for r in rows]


def library_names(library) -> list:
    """Every file name the library knows (synced files and sheet rows), lower-case."""
    names = {display_name(d["name"]).lower() for d in library.doc_meta}
    names |= {display_name(e["file_name"]).lower() for e in library.get_catalog().entries}
    return sorted(names)


def evaluate(questions: list, library, known_names: Optional[list] = None) -> Report:
    report = Report()
    for question, expected in questions:
        if known_names is not None and not any(e in name for e in expected for name in known_names):
            report.not_in_library.append((question, " | ".join(expected)))
            continue
        report.total += 1
        turn = prepare_turn(question, [], library)
        if turn.focus:
            report.focused[question] = turn.focus
        names = [s["file_name"] for s in turn.sources]
        report.top[question] = list(zip(names, turn.source_origins))[:3]
        rank = next((i for i, name in enumerate(names, 1) if any(e in name.lower() for e in expected)), None)
        report.ranks[question] = rank
        report.reciprocal_ranks.append(1.0 / rank if rank else 0.0)
        for k in report.hits:
            if rank and rank <= k:
                report.hits[k] += 1
        if not rank:
            report.misses.append((question, " | ".join(expected), names))
    return report


def compare(questions: list, library) -> tuple:
    """(keyword-only report, keyword + meaning report). Meaning search is
    switched off for the first pass by hiding the embedder, then restored."""
    pg = library.pg
    names = library_names(library)
    saved = pg.embedder
    pg.embedder = None
    try:
        keyword_only = evaluate(questions, library, names)
    finally:
        pg.embedder = saved
    with_meaning = evaluate(questions, library, names)
    return keyword_only, with_meaning


def _rank(r) -> str:
    return f"#{r}" if r else "—"


def comparison_text(keyword_only: Report, with_meaning: Report) -> str:
    lines = ["KEYWORD SEARCH ONLY", *keyword_only.score_lines(), "",
             "KEYWORD + MEANING SEARCH", *with_meaning.score_lines(), "",
             "Question-by-question (rank of the right file: keyword → with meaning):"]
    for question, before in keyword_only.ranks.items():
        after = with_meaning.ranks.get(question)
        if before == after:
            mark = "  "
        elif after and (not before or after < before):
            mark = "↑ "
        else:
            mark = "↓ "
        lines.append(f"  {mark}{_rank(before):>3} → {_rank(after):<3}  {question}")
    not_first = [(q, r) for q, r in with_meaning.ranks.items() if r != 1]
    if not_first:
        lines.append("\nTop 3 sources where the right file wasn't first (with meaning search):")
        for question, rank in not_first:
            lines.append(f"  {_rank(rank)}  {question}")
            for label, report in (("keyword only", keyword_only), ("with meaning", with_meaning)):
                top = report.top.get(question, [])
                lines.append(f"        {label}: " + "; ".join(f"{i}. {name} [{why}]"
                                                          for i, (name, why) in enumerate(top, 1)))
    misses = with_meaning.misses
    if misses:
        lines.append("\nStill not found with meaning search:")
        lines += [f"  - {q}  (expected: {e}; got: {', '.join(got[:3]) or 'nothing'})" for q, e, got in misses]
    if with_meaning.focused:
        lines.append("\nQuestions treated as naming one file (the AI gets more of that file):")
        lines += [f"  - {q}  → {f}" for q, f in with_meaning.focused.items()]
    if with_meaning.not_in_library:
        lines.append("\nExpected file isn't in the library (fix these rows; not scored):")
        lines += [f"  - {q}  (expected: {e})" for q, e in with_meaning.not_in_library]
    return "\n".join(lines)


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    paths = [a for a in argv if not a.startswith("--")]
    if not paths:
        print(__doc__)
        return 1
    from app.config import get_settings
    from app.services import build_services

    services = build_services(get_settings())
    library = services.library
    library.refresh()
    questions = load_questions(paths[0])
    print(f"Search: {library.mode}{' + meaning' if library.meaning_search_on else ''}, "
          f"{library.num_docs} documents, {len(questions)} questions\n")

    if "--compare" in argv:
        if not library.meaning_search_on:
            print("--compare needs EMBEDDINGS=local and a Postgres DATABASE_URL; scoring once instead.\n")
        else:
            print(comparison_text(*compare(questions, library)))
            return 0
    print(evaluate(questions, library, library_names(library)).summary())
    return 0


if __name__ == "__main__":
    sys.exit(main())
