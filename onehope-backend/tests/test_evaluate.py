"""The search evaluation script."""

import pytest

from scripts.evaluate_search import compare, comparison_text, evaluate, library_names, load_questions


def _write(tmp_path, text):
    path = tmp_path / "q.csv"
    path.write_text(text, encoding="utf-8")
    return str(path)


def test_evaluation_scores_and_lists_misses(services, tmp_path):
    questions = load_questions(_write(tmp_path, "question,expected,note\n"
                                                "what is 1for50,1for50,known\n"
                                                "films in Luganda,Jesus Film,known\n"
                                                "zzqq nothing matches,Nonexistent Manual|Also Missing,guess\n"))
    assert questions[2] == ("zzqq nothing matches", ["nonexistent manual", "also missing"])

    report = evaluate(questions, services.library)
    assert report.total == 3
    assert report.hits[1] == 2 and report.hits[6] == 2
    assert abs(report.mrr - 2 / 3) < 1e-9
    assert [m[0] for m in report.misses] == ["zzqq nothing matches"]
    assert "Found in top 1: 2/3 (67%)" in report.summary()


def test_rows_naming_files_not_in_the_library_are_not_scored(services, tmp_path):
    questions = load_questions(_write(tmp_path, "question,expected\n"
                                                "what is 1for50,1for50\n"
                                                "the budget,Printing Budget 2031\n"))
    report = evaluate(questions, services.library, library_names(services.library))
    assert report.total == 1 and report.hits[1] == 1
    assert report.not_in_library == [("the budget", "printing budget 2031")]
    assert "isn't in the library" in report.summary()


def test_compare_runs_keyword_only_then_with_meaning(services, tmp_path, monkeypatch):
    if services.library.mode != "postgres":
        pytest.skip("comparison needs Postgres search")
    pg = services.library.pg
    seen = []

    class FakeEmbedder:
        def embed_query(self, text):
            seen.append(text)
            return [0.0]

    class FakeVectors:
        ready = True

        def search(self, vector, limit, file_id=None):
            return []

    pg.embedder, pg.vectors = FakeEmbedder(), FakeVectors()
    questions = [("what is 1for50", ["1for50"])]
    keyword_only, with_meaning = compare(questions, services.library)
    assert seen == ["what is 1for50"]                     # meaning search used in the 2nd pass only
    assert isinstance(pg.embedder, FakeEmbedder)          # restored afterwards
    text = comparison_text(keyword_only, with_meaning)
    assert "KEYWORD SEARCH ONLY" in text and "#1 → #1" in text
