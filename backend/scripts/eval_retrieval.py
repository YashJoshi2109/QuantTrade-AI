#!/usr/bin/env python
"""Offline retrieval eval for the copilot SEC filings index.

145 labeled questions (tests/copilot/retrieval_eval/cases.jsonl) over 13 real
filings of 10 large caps recorded once from EDGAR (fixtures/), graded by char
span: recall@5/10 (hit rate), MRR@10, nDCG@10 and cov@5 per leg (bm25, dense,
hybrid, reranked) and per chunking (v2 = previous index, v3 = unified chunker
+ contextual header + table chunks).  See tests/copilot/retrieval_eval/harness.py.

No paid calls by default: the dense leg uses a local all-MiniLM-L6-v2 proxy
(embeddings cached under tests/copilot/retrieval_eval/.cache) and the
"reranked" leg a local ms-marco cross-encoder proxy.  Opt-in, paid:
  --embedder openai      production embedder (OPENAI_API_KEY; ~$0.03 for the corpus)
  --rerank cohere|haiku  production rerankers (COHERE_API_KEY / ANTHROPIC_API_KEY;
                         145 calls: cohere ~$0.29, haiku-5-5 ~$0.10)

  python scripts/eval_retrieval.py                          # bm25+dense+hybrid, v2 vs v3
  python scripts/eval_retrieval.py --legs bm25 --configs v3 v3-noheader v3-notables
  python scripts/eval_retrieval.py --rerank ce --expand 450 --json out.json
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests", "copilot", "retrieval_eval"))
os.environ.setdefault("APP_ENV", "test")


def table(results: dict) -> str:
    cols = ["recall@5", "recall@10", "mrr@10", "ndcg@10", "cov@5"]
    lines = ["| config | leg | " + " | ".join(cols) + " |", "|---|---|" + "---|" * len(cols)]
    for cfg, legs in results.items():
        for leg, m in legs.items():
            if leg.startswith("_"):
                continue
            lines.append(f"| {cfg} | {leg} | " + " | ".join(f"{m[c]:.3f}" for c in cols) + " |")
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--configs", nargs="*", default=["v2", "v3"])
    ap.add_argument("--legs", nargs="*", default=["bm25", "dense", "hybrid"])
    ap.add_argument("--embedder", default="minilm", choices=["minilm", "openai"])
    ap.add_argument("--rerank", choices=["ce", "cohere", "haiku"], help="adds the 'reranked' leg")
    ap.add_argument("--expand", type=int, default=0, help="neighbour expansion word cap (v3 only; affects cov@5)")
    ap.add_argument("--per-kind", action="store_true", help="also report text / table questions separately")
    ap.add_argument("--json", help="write the metrics here")
    a = ap.parse_args(argv)
    import harness

    legs = list(a.legs) + (["reranked"] if a.rerank and "reranked" not in a.legs else [])
    out = {}
    for cfg in a.configs:
        t = time.time()
        out[cfg] = harness.evaluate(cfg, legs, embedder=a.embedder, rerank=a.rerank,
                                    expand_words=a.expand if cfg != "v2" else 0, per_kind=a.per_kind)
        print(f"{cfg}: {time.time() - t:.0f}s {out[cfg].get('_mapped', '')}", file=sys.stderr)
    print(f"{len(harness.corpus.cases())} cases, embedder={a.embedder}, rerank={a.rerank}, expand={a.expand}\n")
    print(table(out))
    if a.json:
        with open(a.json, "w") as f:
            json.dump(out, f, indent=1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
