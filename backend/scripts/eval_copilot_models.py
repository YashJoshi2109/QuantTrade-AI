"""Compare Copilot answer models on a fixed question set (free-user model decision).

Replays tests/fixtures/copilot_model_eval.jsonl (57 questions) through the FULL Copilot
pipeline once per model and writes report.json + report.md.  Facts come from the fixture
database / sources, so every model sees identical data.

OFFLINE (default; deterministic fake model clients, spends nothing, proves the harness):

    cd backend && python scripts/eval_copilot_models.py --out /tmp/copilot-model-eval-offline

LIVE (real provider calls; spends money; refuses to start without BOTH flags):

    docker exec -e LLM_EVAL_DAILY_BUDGET_USD=5 quanttrade-backend python scripts/eval_copilot_models.py \\
        --live --max-spend-usd 5 --models claude-sonnet-5,claude-haiku-5-5 --baseline claude-sonnet-5 \\
        --out /tmp/copilot-model-eval

  --estimate-only        print the pre-flight cost estimate and exit (no calls); run this first
  --repeat N             run each case N times and report the spread (one run is noisy at ~50 cases)
  --only QT01,PF02       run some cases
  --cases FILE           another question file

LLM_EVAL_DAILY_BUDGET_USD must be set (>= the cap) for that one invocation: ai_guard refuses every evaluation
call when it is 0 (the default), and this script refuses to start if it is.  No deploy is needed.
The live run estimates its cost first and exits if the estimate is above the cap; while
running it stops before a case that could pass the cap.  Needs ANTHROPIC_API_KEY in the
environment (the production container has it).  See docs/copilot-plan-tiers.md.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("APP_ENV", "development")
os.environ.setdefault("RUN_BACKGROUND_JOBS", "0")

DEFAULT_MODELS = "claude-sonnet-5,claude-haiku-5-5"


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--models", default=DEFAULT_MODELS, help="comma-separated model ids (default: %(default)s)")
    ap.add_argument("--baseline", default="", help="the model the others are compared with (default: the first)")
    ap.add_argument("--cases", default="", help="question file (default: tests/fixtures/copilot_model_eval.jsonl)")
    ap.add_argument("--only", default="", help="comma-separated case ids")
    ap.add_argument("--out", default="", help="report directory (default: /tmp/copilot-model-eval/<UTC time>)")
    ap.add_argument("--live", action="store_true", help="call the real providers (spends money; needs --max-spend-usd)")
    ap.add_argument("--max-spend-usd", type=float, default=None, help="hard spend cap for a live run")
    ap.add_argument("--repeat", type=int, default=1, help="run every case N times and report the spread (default 1)")
    ap.add_argument("--estimate-only", action="store_true", help="print the cost estimate and exit")
    return ap.parse_args(argv)


async def main(argv=None) -> int:
    a = parse_args(argv)
    from app.services.copilot import modeleval as me

    if a.live:
        try:
            me.guard_live(a.live, a.max_spend_usd)
        except me.LiveGuardError as e:
            print(f"refusing to start: {e}", file=sys.stderr)
            return 2
    elif a.max_spend_usd is not None:
        print("note: --max-spend-usd only applies with --live", file=sys.stderr)

    logging.basicConfig(level=logging.WARNING)
    logging.getLogger("copilot.trace").setLevel(logging.ERROR)
    logging.getLogger("copilot.trace").propagate = False
    from app.services import ai_guard
    from app.services.copilot import route_log
    route_log.set_sink(lambda e: None)                    # both modes: never write copilot_route_events
    if not a.live:
        ai_guard.set_store(ai_guard.MemoryStore())        # never touch shared Redis counters offline
        ai_guard.set_persist_sink(lambda e: None)
    # Live mode keeps the ai_guard eval spend counter and ai_usage rows (feature "copilot_model_eval", tier "eval",
    # synthetic user id -224): that is real cost accounting.  Everything else the engine would write is
    # suppressed inside modeleval.isolated_writes (see its docstring).

    models = [m.strip() for m in a.models.split(",") if m.strip()]
    only = {x.strip() for x in a.only.split(",") if x.strip()}
    cases = me.load_cases(Path(a.cases) if a.cases else me.CASES_FILE)
    cases = [c for c in cases if not only or c["id"] in only]
    if not cases or not models:
        print("nothing to run", file=sys.stderr)
        return 2
    est = me.estimate_run_cost(models, len(cases) * max(1, a.repeat))
    print(f"{len(cases)} cases x {len(models)} models; estimated live cost ${est:.2f} "
          f"(typical answer: {me.TYPICAL_IN_TOKENS:,} in / {me.TYPICAL_OUT_TOKENS} out tokens per model)")
    if a.estimate_only:
        return 0

    factory = me.LiveModelFactory() if a.live else me.FakeModelFactory()
    try:
        run = await me.run_evaluation(cases, models, factory, baseline=a.baseline or None,
                                      spend_cap_usd=a.max_spend_usd, progress=print, repeat=a.repeat)
    except me.SpendCapReached as e:
        print(f"refusing to start: {e}", file=sys.stderr)
        return 2
    out = Path(a.out) if a.out else Path("/tmp/copilot-model-eval") / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    jp, mp = me.write_reports(run, out)
    print(f"\nreport: {mp}\n        {jp}")
    verdicts = run.verdicts()
    for m, v in verdicts.items():
        print(f"{m} vs {run.baseline}: {'PASS' if v.passed else 'FAIL'}" + ("" if v.passed else "  - " + "; ".join(v.reasons)))
    if run.stopped_early:
        print(f"stopped early: {run.stopped_early}")
    if not a.live:
        print("offline mode uses fake clients: the verdicts above test the harness, not the models.")
        return 0
    return 0 if all(v.passed for v in verdicts.values()) and not run.stopped_early else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
