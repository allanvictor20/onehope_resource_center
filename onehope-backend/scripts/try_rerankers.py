"""Experiment: which re-ranking model helps, and what does it cost?"""
import logging, resource, sys, time
from fastembed.rerank.cross_encoder import TextCrossEncoder
from app.config import get_settings
from app.search.ranking import reciprocal_rank_fusion
from app.services import build_services
from scripts.evaluate_search import evaluate, library_names, load_questions

logging.disable(logging.CRITICAL)
svc = build_services(get_settings()); lib = svc.library; lib.refresh()
qs = load_questions("eval/questions.csv"); names = library_names(lib)

def line(tag, r, extra=""):
    print(f"{tag:58} top1 {r.hits[1]}/{r.total} top3 {r.hits[3]} top6 {r.hits[6]} mrr {sum(r.reciprocal_ranks)/r.total:.3f} {extra}", flush=True)

base = evaluate(qs, lib, names); line("no re-ranking", base)
class Rer:
    def __init__(s, m, n, chars, mode): s.m, s.n, s.chars, s.mode, s.cache, s.cpu, s.calls = m, n, chars, mode, {}, 0.0, 0
    def rerank(s, q, ranked):
        head, tail = ranked[:s.n], ranked[s.n:]
        docs = [f"{c['file_name']}\n{c['text']}"[:s.chars] for c in head]
        t = time.process_time(); sc = list(s.m.rerank(q, docs, batch_size=4)); s.cpu += time.process_time() - t; s.calls += 1
        new = [c for _, c in sorted(zip(sc, head), key=lambda x: -x[0])]
        if s.mode == "blend": new = reciprocal_rank_fusion(head, new)
        return new + tail
for name in ("Xenova/ms-marco-MiniLM-L-6-v2", "jinaai/jina-reranker-v1-tiny-en", "jinaai/jina-reranker-v1-turbo-en", "Xenova/ms-marco-MiniLM-L-12-v2"):
    m0 = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024
    model = TextCrossEncoder(name, cache_dir=".model_cache", threads=1); list(model.rerank("a", ["b"]))
    for n, chars in ((20, 2000), (20, 700), (10, 700)):
        for mode in ("pure", "blend"):
            r = Rer(model, n, chars, mode); lib.pg.reranker = r
            rep = evaluate(qs, lib, names)
            line(f"{name.split('/')[1]} n={n} chars={chars} {mode}", rep, f"cpu/question {r.cpu/max(1,r.calls):.2f}s → server ≈ {r.cpu/max(1,r.calls)/0.15:.1f}s")
            if mode == "blend" and n == 20 and chars == 2000:
                print("   changed:", [(q[:45], base.ranks[q], rep.ranks[q]) for q in base.ranks if base.ranks[q] != rep.ranks[q]])
    print("   peak memory MB", m0, "→", resource.getrusage(resource.RUSAGE_SELF).ru_maxrss // 1024, flush=True)
