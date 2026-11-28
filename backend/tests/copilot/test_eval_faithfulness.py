"""Faithfulness judge script: request shape, scoring and eval-budget charging (fake client, no calls)."""
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from app.services import ai_guard

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "eval_faithfulness.py"


def _mod():
    spec = importlib.util.spec_from_file_location("eval_faithfulness", SCRIPT)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


class FakeClient:
    def __init__(self, claims, stop="end_turn"):
        self.sent = []
        self.body = json.dumps({"claims": claims})
        self.stop = stop
        self.messages = self

    def create(self, **kw):
        self.sent.append(kw)
        return NS(stop_reason=self.stop, content=[NS(type="text", text=self.body)],
                  usage=NS(input_tokens=3000, output_tokens=600, cache_read_input_tokens=0,
                           cache_creation_input_tokens=0))


REC = {"id": "Q1", "question": "What was revenue?", "answer": "Revenue was $10B [1], up 5%.",
       "citations": [{"n": 1, "id": "filing:x", "label": "AAPL 10-K", "text": "Revenue was $10 billion."}]}


def test_judge_scores_claims_and_charges_eval_budget(monkeypatch):
    m = _mod()
    monkeypatch.setenv("LLM_EVAL_DAILY_BUDGET_USD", "5")
    c = FakeClient([{"claim": "Revenue was $10B", "label": "supported", "excerpts": [1], "reason": ""},
                    {"claim": "up 5%", "label": "unsupported", "excerpts": [], "reason": ""},
                    {"claim": "not advice", "label": "not_citable", "excerpts": [], "reason": ""}])
    with ai_guard.eval_context("faithfulness_judge"):
        out = m.judge(c, REC)
    assert out["faithfulness"] == 0.5 and out["counts"]["not_citable"] == 1
    assert out["cost_usd"] == pytest.approx(ai_guard.estimate_cost("claude-sonnet-5-5", 3000, 600))
    kw = c.sent[0]
    assert kw["model"] == "claude-sonnet-5-5" and kw["output_config"]["format"]["type"] == "json_schema"
    assert "thinking" not in kw and "temperature" not in kw
    assert "[1] AAPL 10-K\nRevenue was $10 billion." in kw["messages"][0]["content"]


def test_judge_refused_without_eval_budget(monkeypatch):
    m = _mod()
    monkeypatch.setenv("LLM_EVAL_DAILY_BUDGET_USD", "0")
    with ai_guard.eval_context("faithfulness_judge"), pytest.raises(ai_guard.AIQuotaError):
        m.judge(FakeClient([]), REC)


def test_scorecard_loader_uses_snippets_and_fields(tmp_path):
    m = _mod()
    p = tmp_path / "scorecard.json"
    p.write_text(json.dumps({"rows": [{"id": "Q2", "question": "q", "answer": "a", "citations": [
        {"n": 1, "id": "filing:1", "label": "10-K", "snippet": "verbatim"},
        {"n": 2, "id": "quote:AAPL", "kind": "quote", "label": "AAPL quote", "price": 201.5}]},
        {"id": "Q3", "answer": None}]}))
    recs = m.load(str(p), True)
    assert len(recs) == 1 and recs[0]["citations"][0]["text"] == "verbatim"
    assert json.loads(recs[0]["citations"][1]["text"])["price"] == 201.5
