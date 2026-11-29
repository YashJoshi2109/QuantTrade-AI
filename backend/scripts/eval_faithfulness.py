#!/usr/bin/env python
"""Opt-in faithfulness judge: is every claim in a copilot answer supported by
the excerpts it cites?  (claude-sonnet-5-5 as the judge; eval budget only.)

Input: JSONL, one answer per line
  {"id": "...", "question": "...", "answer": "...",
   "citations": [{"n": 1, "id": "filing:...", "label": "...", "text": "<cited excerpt>"}]}
Produce it from a live institutional eval run:
  python scripts/run_institutional_eval.py --live -v --out /tmp/inst
  python scripts/eval_faithfulness.py --from-scorecard /tmp/inst/scorecard.json
(``-v`` stores each answer and its citation events; a filing citation's text
is the excerpt shown in the UI chip, at most 600 characters; other facts are
judged on their UI fields: value, period, source).

Per answer the judge splits the answer into atomic claims and labels each
  supported      stated by a cited excerpt (numbers must match)
  unsupported    no cited excerpt states it
  contradicted   a cited excerpt says otherwise
  not_citable    framing / disclaimer / arithmetic on supported numbers
and the script reports faithfulness = supported / (supported + unsupported +
contradicted), per answer and overall, plus the worst claims.

Spend: every call goes through ai_guard on the EVAL budget only
(LLM_EVAL_DAILY_BUDGET_USD; 0 = refused, nothing is spent), never the system
or user budgets.  Cost on claude-sonnet-5-5 ($2 / $10 per MTok): ~3-6k input +
~0.6-1.2k output tokens per answer -> about $0.01-0.02 per answer, ~$0.25-0.50
for the 24-question institutional set.  --max-usd stops the run early.
Needs ANTHROPIC_API_KEY.  Never run in CI / tests.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, List

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

MODEL = os.getenv("FAITHFULNESS_JUDGE_MODEL", "claude-sonnet-5-5")
MAX_TOKENS = 4000
LABELS = ["supported", "unsupported", "contradicted", "not_citable"]

SYSTEM = """You grade the faithfulness of answers written by a financial research assistant.
You receive a question, the assistant's answer, and the numbered source excerpts the answer cites.
Split the answer into atomic factual claims (one fact or number each) and label every claim:
- supported: a cited excerpt states it; numbers, periods and units must match (rounding to the precision shown is fine)
- unsupported: none of the cited excerpts states it (even if it may be true)
- contradicted: a cited excerpt states something different
- not_citable: framing, caveats, disclaimers, or arithmetic computed only from supported numbers
Judge only against the excerpts given, never against your own knowledge. Quote each claim briefly.
For each claim list the excerpt numbers you relied on (empty when none)."""

SCHEMA = {
    "type": "object",
    "properties": {
        "claims": {"type": "array", "items": {
            "type": "object",
            "properties": {"claim": {"type": "string"}, "label": {"type": "string", "enum": LABELS},
                           "excerpts": {"type": "array", "items": {"type": "integer"}},
                           "reason": {"type": "string"}},
            "required": ["claim", "label", "excerpts", "reason"], "additionalProperties": False}},
    },
    "required": ["claims"], "additionalProperties": False,
}


def _fields(c: Dict[str, Any]) -> str:
    """A non-excerpt citation (quote, XBRL value, ratio ...): its UI fields as JSON."""
    return json.dumps({k: v for k, v in c.items() if k not in ("n", "id", "kind") and v not in (None, "", [])},
                      default=str)


def load(path: str, from_scorecard: bool) -> List[Dict[str, Any]]:
    if from_scorecard:
        rows = json.loads(Path(path).read_text())["rows"]
        out = []
        for r in rows:
            if not r.get("answer"):
                continue
            out.append({"id": r["id"], "question": r.get("question") or r["id"], "answer": r["answer"],
                        "citations": [{"n": c.get("n"), "id": c.get("id"), "label": c.get("label"),
                                       "text": c.get("snippet") or c.get("text") or _fields(c)}
                                      for c in r.get("citations") or []]})
        return out
    return [json.loads(ln) for ln in Path(path).read_text().splitlines() if ln.strip()]


def prompt(rec: Dict[str, Any]) -> str:
    ex = "\n\n".join(f"[{c.get('n') or i + 1}] {c.get('label') or c.get('id') or ''}\n{c.get('text') or ''}"
                     for i, c in enumerate(rec.get("citations") or []))
    return (f"<question>\n{rec['question']}\n</question>\n\n<answer>\n{rec['answer']}\n</answer>\n\n"
            f"<excerpts>\n{ex or '(the answer cites no excerpts)'}\n</excerpts>")


def judge(client, rec: Dict[str, Any]) -> Dict[str, Any]:
    from app.services import ai_guard
    text = prompt(rec)
    res = ai_guard.reserve("anthropic", MODEL, est_input_tokens=ai_guard.estimate_tokens(SYSTEM + text) + 300,
                           est_output_tokens=MAX_TOKENS)
    try:
        r = client.messages.create(
            model=MODEL, max_tokens=MAX_TOKENS, system=SYSTEM,
            messages=[{"role": "user", "content": text}],
            output_config={"effort": "medium", "format": {"type": "json_schema", "schema": SCHEMA}},
            # server-side refusal fallback (routes a declined request by category)
            extra_headers={"anthropic-beta": "server-side-fallback-2026-07-01"},
            extra_body={"fallbacks": "default"},
        )
    except Exception:
        res.release()
        raise
    u = r.usage
    cost = res.commit(input_tokens=u.input_tokens, output_tokens=u.output_tokens,
                      cache_read_tokens=getattr(u, "cache_read_input_tokens", 0) or 0,
                      cache_write_tokens=getattr(u, "cache_creation_input_tokens", 0) or 0)
    if r.stop_reason == "refusal":
        return {"error": "refusal", "cost_usd": cost}
    if r.stop_reason == "max_tokens":
        return {"error": "max_tokens", "cost_usd": cost}
    body = next((b.text for b in r.content if b.type == "text"), "{}")
    claims = json.loads(body).get("claims", [])
    n = {k: sum(1 for c in claims if c.get("label") == k) for k in LABELS}
    graded = n["supported"] + n["unsupported"] + n["contradicted"]
    return {"claims": claims, "counts": n, "faithfulness": round(n["supported"] / graded, 3) if graded else None,
            "cost_usd": cost}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--input", help="answers JSONL (format above)")
    src.add_argument("--from-scorecard", help="scorecard.json of run_institutional_eval.py -v")
    ap.add_argument("--out", help="write per-answer judgements (JSON)")
    ap.add_argument("--max-usd", type=float, default=1.0, help="stop once this much has been spent")
    ap.add_argument("--limit", type=int, default=0)
    a = ap.parse_args(argv)
    try:
        from app.config_aws import inject_aws_secrets
        inject_aws_secrets()
    except Exception:  # noqa: BLE001 — local runs use the environment
        pass
    if not os.getenv("ANTHROPIC_API_KEY"):
        print("ANTHROPIC_API_KEY is not set; nothing judged")
        return 2
    import anthropic
    from app.services import ai_guard

    recs = load(a.from_scorecard or a.input, bool(a.from_scorecard))
    if a.limit:
        recs = recs[:a.limit]
    client = anthropic.Anthropic(max_retries=2)
    results, spent = [], 0.0
    with ai_guard.eval_context("faithfulness_judge"):
        for rec in recs:
            if spent >= a.max_usd:
                print(f"stopping: spent ${spent:.3f} >= --max-usd {a.max_usd}")
                break
            try:
                j = judge(client, rec)
            except ai_guard.AIQuotaError as e:
                print(f"stopped by the eval budget: {e.detail}")
                break
            spent += j.get("cost_usd") or 0.0
            results.append({"id": rec.get("id"), **j})
            f = j.get("faithfulness")
            print(f"{rec.get('id')}: faithfulness={f if f is not None else '-'} {j.get('counts') or j.get('error')}")
    totals = {k: sum((r.get("counts") or {}).get(k, 0) for r in results) for k in LABELS}
    graded = totals["supported"] + totals["unsupported"] + totals["contradicted"]
    summary = {"model": MODEL, "answers": len(results), "claims": totals,
               "faithfulness": round(totals["supported"] / graded, 3) if graded else None,
               "spent_usd": round(spent, 4)}
    print(json.dumps(summary, indent=1))
    worst = [(r["id"], c) for r in results for c in r.get("claims") or [] if c["label"] in ("contradicted", "unsupported")]
    for rid, c in worst[:15]:
        print(f"  {rid} {c['label']}: {c['claim'][:140]}")
    if a.out:
        Path(a.out).write_text(json.dumps({"summary": summary, "results": results}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
