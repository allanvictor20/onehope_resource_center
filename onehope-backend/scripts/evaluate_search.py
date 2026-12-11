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
alternatives separated by |). Then, from onehope-backend/:

    python -m scripts.evaluate_search eval/questions.csv

It uses the same settings as the server (.env or environment variables), so
with DATABASE_URL set it tests the real library. For each question it looks
at the source links the user would see and reports:

    found in top 1 / top 3 / top 6   how often the right file was there
    mean reciprocal rank (MRR)       1.0 if always first, 0.5 if always second…

Run it before and after a change (for example EMBEDDINGS=off, then
EMBEDDINGS=local) and compare.
"""

import csv
import sys
from dataclasses import dataclass, field

from app.chat import prepare_turn


@dataclass
class Report:
    total: int = 0
    hits: dict = field(default_factory=lambda: {1: 0, 3: 0, 6: 0})
    reciprocal_ranks: list = field(default_factory=list)
    misses: list = field(default_factory=list)

    @property
    def mrr(self) -> float:
        return sum(self.reciprocal_ranks) / len(self.reciprocal_ranks) if self.reciprocal_ranks else 0.0

    def summary(self) -> str:
        lines = [f"Questions: {self.total}"]
        for k, n in self.hits.items():
            pct = 100 * n / self.total if self.total else 0
            lines.append(f"Found in top {k}: {n}/{self.total} ({pct:.0f}%)")
        lines.append(f"Mean reciprocal rank: {self.mrr:.2f}")
        if self.misses:
            lines.append("\nNot found:")
            lines += [f"  - {q}  (expected: {e}; got: {', '.join(got[:3]) or 'nothing'})"
                      for q, e, got in self.misses]
        return "\n".join(lines)


def load_questions(path: str) -> list:
    with open(path, newline="", encoding="utf-8-sig") as fh:
        rows = [r for r in csv.DictReader(fh) if (r.get("question") or "").strip()]
    return [(r["question"].strip(), [e.strip().lower() for e in (r.get("expected") or "").split("|") if e.strip()])
            for r in rows]


def evaluate(questions: list, library) -> Report:
    report = Report()
    for question, expected in questions:
        report.total += 1
        names = [s["file_name"] for s in prepare_turn(question, [], library).sources]
        rank = next((i for i, name in enumerate(names, 1) if any(e in name.lower() for e in expected)), None)
        report.reciprocal_ranks.append(1.0 / rank if rank else 0.0)
        for k in report.hits:
            if rank and rank <= k:
                report.hits[k] += 1
        if not rank:
            report.misses.append((question, " | ".join(expected), names))
    return report


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not argv:
        print(__doc__)
        return 1
    from app.config import get_settings
    from app.services import build_services

    services = build_services(get_settings())
    services.library.refresh()
    print(f"Search: {services.library.mode}"
          f"{' + meaning' if services.library.meaning_search_on else ''}, "
          f"{services.library.num_docs} documents\n")
    print(evaluate(load_questions(argv[0]), services.library).summary())
    return 0


if __name__ == "__main__":
    sys.exit(main())
