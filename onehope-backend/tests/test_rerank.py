"""Re-ordering search results with a Groq model (app/search/rerank.py)."""

from types import SimpleNamespace

from app.search.rerank import CANDIDATES, GroqReranker

PASSAGES = [{"file_name": f"f{i}.pdf", "text": f"text {i}", "chunk_id": i} for i in range(25)]


def _reranker(reply):
    calls = []

    def create(**kw):
        calls.append(kw)
        if isinstance(reply, Exception):
            raise reply
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=reply))])
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    client.with_options = lambda **kw: client
    return GroqReranker(SimpleNamespace(client=lambda: client), "openai/gpt-oss-20b"), calls


def _ids(passages):
    return [p["chunk_id"] for p in passages]


def test_chosen_passages_come_first_and_nothing_is_lost():
    r, calls = _reranker('{"best": [3, 1, 3, 99]}')
    out = _ids(r.rerank("q", PASSAGES))
    assert out[:4] == [2, 0, 1, 3] and sorted(out) == list(range(25))
    sent = calls[0]["messages"][1]["content"]
    assert f"[{CANDIDATES}]" in sent and f"[{CANDIDATES + 1}]" not in sent


def test_any_problem_keeps_the_ordinary_order():
    for reply in (RuntimeError("rate limit"), "", "sorry", '{"best": []}', '{"best": "x"}', '{"other": 1}'):
        r, _ = _reranker(reply)
        assert _ids(r.rerank("q", PASSAGES)) == list(range(25)), reply
    r, calls = _reranker("{}")
    assert r.rerank("q", PASSAGES[:1]) == PASSAGES[:1] and calls == []
