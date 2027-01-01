"""Experiment: does re-ranking by a Groq model help? One paced pass."""
import logging, re, time
from app.config import get_settings
from app.search.ranking import reciprocal_rank_fusion
from app.search.rerank import CANDIDATES, GroqReranker
from app.services import build_services
from scripts.evaluate_search import evaluate, library_names, load_questions

logging.disable(logging.CRITICAL)
st = get_settings(); print("key present:", bool(st.groq_api_key))
svc = build_services(st); lib = svc.library; lib.refresh()
qs = load_questions("eval/new_questions.csv"); names = library_names(lib)
def line(tag, r): print(f"{tag:22} top1 {r.hits[1]}/{r.total} top3 {r.hits[3]} top6 {r.hits[6]} mrr {sum(r.reciprocal_ranks)/r.total:.3f}", flush=True)
base = evaluate(qs, lib, names); line("no re-ranking", base)
real = GroqReranker(svc.llm, "openai/gpt-oss-20b")
class Cached:
    def __init__(s): s.order, s.times, s.failed, s.mode = {}, [], [], "pure"
    def rerank(s, q, ranked):
        head, tail = ranked[:CANDIDATES], ranked[CANDIDATES:]
        if q not in s.order:
            s.order[q] = None
            for attempt in range(3):
                t = time.time()
                try:
                    s.order[q] = real.choose(q, head, timeout=30); s.times.append(time.time() - t); break
                except Exception as e:
                    why = re.sub(r"org_\w+", "org", str(e))[:260]
                    if "per day" in why.lower() or "tpd" in why.lower() or "rpd" in why.lower(): break
                    time.sleep(35)
            if s.order[q] is None: s.failed.append((q[:50], why))
            time.sleep(24)
        o = s.order[q]
        if o is None: return ranked
        new = [head[i] for i in o] + [p for i, p in enumerate(head) if i not in o]
        return (reciprocal_rank_fusion(head, new) if s.mode == "blend" else new) + tail
c = Cached(); lib.pg.reranker = c
for mode in ("pure", "blend"):
    c.mode = mode; r = evaluate(qs, lib, names); line(f"groq {mode}", r)
    print("  changed:", [(q[:50], base.ranks[q], r.ranks[q]) for q in base.ranks if base.ranks[q] != r.ranks[q]], flush=True)
t = sorted(c.times)
if t: print(f"time: median {t[len(t)//2]:.2f}s, slowest {t[-1]:.2f}s, calls {len(t)}")
print("failed:", c.failed)
