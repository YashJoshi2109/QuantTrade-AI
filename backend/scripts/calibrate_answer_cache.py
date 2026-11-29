"""
Calibrate the semantic answer cache threshold against the REAL embedding model.

Runs tests/copilot/answer_cache_eval.jsonl through the real store/lookup path
(in-memory SQLite, threshold disabled so every pair reaches the gate), embeds
with the pinned EMBED_MODEL through the guarded, cost-metered client (30-day
embedding cache), and prints precision / recall per threshold, overall and per
lane. Not part of CI: it makes paid embedding calls (~300 short texts, well
under 1 cent with text-embedding-3-small) and refuses to run without --yes.

  cd backend && python scripts/calibrate_answer_cache.py --yes
  python scripts/calibrate_answer_cache.py --yes --thresholds 0.85,0.88,0.9,0.92,0.94 --json out.json
  python scripts/calibrate_answer_cache.py --hashing     # offline, deterministic test embedder

Pick per lane the lowest threshold with near-miss rejection == 100% (precision
of hits == 1.0), then set COPILOT_ANSWER_CACHE_THRESHOLD_<LANE>.
"""
import argparse
import json
import os
import sys

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.services.copilot import answer_cache_eval as ev  # noqa: E402
from app.services.copilot.answer_cache import GuardedEmbedder  # noqa: E402


def _table(signals, thresholds):
    print(f"{'thr':>6} {'para hit':>9} {'recall':>7} {'nm leak':>8} {'precision':>9}  leaked")
    for t in thresholds:
        r = ev.score(signals, t)
        hits = r["paraphrase_hits"] + r["near_miss_leaks"]
        precision = (r["paraphrase_hits"] / hits) if hits else 1.0
        print(f"{t:>6.3f} {r['paraphrase_hits']:>4}/{r['paraphrases']:<4} {r['paraphrase_hit_rate'] or 0:>7.1%} "
              f"{r['near_miss_leaks']:>8} {precision:>9.1%}  {','.join(r['leaked_ids'][:6])}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--yes", action="store_true", help="confirm paid embedding calls")
    ap.add_argument("--hashing", action="store_true", help="use the offline hashing test embedder")
    ap.add_argument("--thresholds", default="0.80,0.85,0.88,0.90,0.92,0.94,0.96")
    ap.add_argument("--json", help="write per-pair signals to this file")
    args = ap.parse_args()
    if not args.hashing and not args.yes:
        print("Refusing to make paid embedding calls without --yes (or use --hashing).")
        return 2
    embedder = ev.HashingEmbedder() if args.hashing else GuardedEmbedder()
    print(f"embedder: {embedder.key}")
    pairs = ev.load_pairs()
    signals = ev.measure(pairs, embedder)
    thresholds = [float(x) for x in args.thresholds.split(",") if x.strip()]

    print(f"\nALL LANES ({len(pairs)} pairs)")
    _table(signals, thresholds)
    lanes = sorted({p["lane"] for p in pairs})
    lane_of = {p["id"]: p["lane"] for p in pairs}
    for lane in lanes:
        sub = [s for s in signals if lane_of[s.id] == lane]
        if any(s.expect == "hit" for s in sub):
            print(f"\n{lane} ({len(sub)} pairs)")
            _table(sub, thresholds)

    gate_leaks = ev.score(signals, -1.0)["gate_only_leaks"]
    print(f"\ngate-only near-miss leaks (must be empty): {gate_leaks}")
    print("\nlowest-similarity paraphrases (embedder recall limits):")
    for s in sorted((s for s in signals if s.expect == "hit"), key=lambda s: s.similarity or 0)[:8]:
        p = next(p for p in pairs if p["id"] == s.id)
        print(f"  {s.similarity or 0:.3f}  {s.id}: {p['a']!r} ~ {p['b']!r}")
    print("\nhighest-similarity semantic near-misses (threshold must stay above these):")
    for s in sorted((s for s in signals if s.expect == "miss" and s.gate == "ok"),
                    key=lambda s: -(s.similarity or 0))[:8]:
        p = next(p for p in pairs if p["id"] == s.id)
        print(f"  {s.similarity or 0:.3f}  {s.id}: {p['a']!r} ~ {p['b']!r}")
    if args.json:
        with open(args.json, "w") as f:
            json.dump([s.__dict__ for s in signals], f, indent=1)
        print(f"\nwrote {args.json}")
    return 1 if gate_leaks else 0


if __name__ == "__main__":
    sys.exit(main())
