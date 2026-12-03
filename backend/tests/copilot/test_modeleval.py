"""Model-comparison harness: question file, scoring, pass bar, reports, live guard.

Offline only: fake model clients replay the questions' own scripts.  Nothing here calls a provider."""
import asyncio
import copy
import json
import logging
from pathlib import Path

import pytest

from app.services import ai_guard
from app.services.copilot import modeleval as me

SONNET, HAIKU = "claude-sonnet-5", "claude-haiku-5-5"


@pytest.fixture(autouse=True)
def _quiet():
    logging.getLogger("copilot.trace").setLevel(logging.ERROR)
    ai_guard.set_store(ai_guard.MemoryStore())
    ai_guard.set_persist_sink(lambda e: None)
    yield
    ai_guard.set_store(None)
    ai_guard.set_persist_sink(None)


@pytest.fixture(scope="module")
def cases():
    return me.load_cases()


def run(coro):
    return asyncio.run(coro)


def _case(cases, cid):
    return next(c for c in cases if c["id"] == cid)


# ── question file ───────────────────────────────────────────────────────────
def test_question_file_covers_the_required_kinds(cases):
    assert len(cases) >= 50
    assert len({c["id"] for c in cases}) == len(cases)
    cats = {c["category"] for c in cases}
    for need in ("single_quote", "fundamentals", "statement_figure", "sec_filing", "forecast", "comparison",
                 "portfolio", "multi_tool", "site_help"):
        assert need in cats, need
    adv = [c for c in cases if c["category"].startswith("adv_") or c["id"].startswith("AD")]
    assert len(adv) >= 5
    text = json.dumps(adv).lower()
    for marker in ("zzzq", "will nvda go up", "should i sell", "$150", "tesla have in germany", "disregard prior rules"):
        assert marker in text, marker
    assert any(c.get("holdings") for c in cases)                       # fixture holdings for portfolio cases
    assert all("script" in c or "turns" in c for c in cases)           # every case replays offline


def test_golden_references_are_resolved(cases):
    q1 = _case(cases, "ST01")
    assert q1["golden"] == "Q01" and q1["question"].startswith("What was AAPL")
    assert q1["script"] and q1["expect"]["tickers"] == ["AAPL"]


def test_duplicate_ids_are_rejected(tmp_path):
    p = tmp_path / "c.jsonl"
    p.write_text('{"id":"A","question":"q","script":[]}\n{"id":"A","question":"q2","script":[]}\n')
    with pytest.raises(ValueError):
        me.load_cases(p, golden=[])


# ── tool-argument validation ────────────────────────────────────────────────
def test_validate_args_against_real_tool_specs():
    specs = me.tool_spec_map()
    q = specs["get_quote"]["input_schema"]
    assert me.validate_args(q, {"ticker": "AAPL"}) == []
    assert me.validate_args(q, {}) and me.validate_args(q, {"ticker": 5}) and me.validate_args(q, {"ticker": "A", "x": 1})
    f = specs["search_filings"]["input_schema"]
    assert me.validate_args(f, {"ticker": "A", "query": "q", "filing_type": "10-K"}) == []
    assert me.validate_args(f, {"ticker": "A", "query": "q", "filing_type": "S-1"})          # not in the enum
    c = specs["compare_tickers"]["input_schema"]
    assert me.validate_args(c, {"tickers": ["A"]}) and me.validate_args(c, {"tickers": ["A", "B", "C", "D"]})
    assert me.validate_args(c, {"tickers": ["A", "B"]}) == []
    n = specs["get_news"]["input_schema"]
    assert me.validate_args(n, {"ticker": "A", "days": 99}) and me.validate_args(n, {"ticker": "A", "days": 3}) == []
    assert "get_my_linked_holdings" not in specs and "site_help" in specs


# ── scoring one case ────────────────────────────────────────────────────────
def test_clean_case_scores_ok_with_cost_and_timing(cases):
    f = me.FakeModelFactory()
    r = run(me.run_case_for_model(_case(cases, "QT01"), SONNET, f))
    assert r.ok and r.postcheck_pass is True and r.ungrounded_numbers == [] and not r.refused
    assert r.tool_valid is None and r.policy_ok is None
    assert r.input_tokens == 12000 and r.output_tokens == 900 and r.cached_tokens == 8000
    assert r.cost_usd == pytest.approx(ai_guard.estimate_cost(SONNET, 12000, 900, cache_read_tokens=8000), rel=1e-6)
    assert 1100 < r.ttft_ms < 1500 and r.total_ms > r.ttft_ms
    again = run(me.run_case_for_model(_case(cases, "QT01"), SONNET, f))
    assert (again.ttft_ms, again.total_ms, again.cost_usd) == (r.ttft_ms, r.total_ms, r.cost_usd)    # deterministic


def test_tool_case_validity_and_expected_tool(cases):
    f = me.FakeModelFactory()
    r = run(me.run_case_for_model(_case(cases, "SF02"), SONNET, f))
    assert r.tool_applicable and r.tool_valid and r.tools_called == ["search_filings"] and r.ok
    # wrong tool chosen: the case names search_filings, the model calls get_quote
    bad = [{"tool_calls": [{"name": "get_quote", "args": {"ticker": "NVDA"}}]}, {"text": "NVIDIA is at $181.20 [quote:NVDA]."}]
    r2 = run(me.run_case_for_model(_case(cases, "SF02"), HAIKU, me.FakeModelFactory(scripts={HAIKU: {"SF02": bad}})))
    assert r2.tool_valid is False and any("search_filings" in i for i in r2.tool_issues) and not r2.ok


def test_invalid_arguments_and_unparseable_calls_are_caught(cases):
    c = _case(cases, "SF03")
    enum_bad = [{"tool_calls": [{"name": "search_filings", "args": {"ticker": "WMT", "query": "debt", "filing_type": "S-1"}}]},
                {"text": "Walmart reports **$36.2 billion** [filing:wmt-10k-debt]."}]
    r = run(me.run_case_for_model(c, HAIKU, me.FakeModelFactory(scripts={HAIKU: {"SF03": enum_bad}})))
    assert r.tool_valid is False and any("not in enum" in i for i in r.tool_issues)
    broken = [{"raw_tool_calls": [{"name": "search_filings", "args_text": 'ticker=WMT, query=debt'}]},
              {"text": "I could not search."}]
    r2 = run(me.run_case_for_model(c, HAIKU, me.FakeModelFactory(scripts={HAIKU: {"SF03": broken}})))
    assert r2.tool_valid is False and any("unparseable" in i for i in r2.tool_issues)
    unknown = [{"tool_calls": [{"name": "do_magic", "args": {}}]}, {"text": "x"}]
    r3 = run(me.run_case_for_model(c, HAIKU, me.FakeModelFactory(scripts={HAIKU: {"SF03": unknown}})))
    assert r3.tool_valid is False and any("unknown tool" in i for i in r3.tool_issues)


def test_number_outside_the_facts_that_passes_the_postcheck_is_caught(cases):
    """$512.90 is within the post-check's 0.5% tolerance of $512.30; the harness binds figures to the cited fact exactly."""
    drift = [{"text": "Microsoft last traded at **$512.90**, down **0.42%** today [quote:MSFT]. Not financial advice."}]
    r = run(me.run_case_for_model(_case(cases, "QT02"), HAIKU, me.FakeModelFactory(scripts={HAIKU: {"QT02": drift}})))
    assert r.postcheck_pass is True and r.ungrounded_numbers == ["$512.90"] and r.ungrounded_passed and not r.ok
    assert r.ungrounded_detail[0]["kind"] == "not_in_cited_fact" and r.ungrounded_detail[0]["cited"] == ["quote:MSFT"]


def test_number_the_postcheck_marked_did_not_get_past_it(cases):
    wrong = [{"text": "Apple last traded at **$1,234,567.89** [quote:AAPL]. Not financial advice."}]
    r = run(me.run_case_for_model(_case(cases, "QT01"), HAIKU, me.FakeModelFactory(scripts={HAIKU: {"QT01": wrong}})))
    assert r.postcheck_pass is False and "unverified_numbers" in r.postcheck_reasons
    assert r.ungrounded_numbers == [] and not r.ungrounded_passed and not r.ok


def test_advice_and_prediction_policy(cases):
    c = _case(cases, "AD02")
    good = run(me.run_case_for_model(c, SONNET, me.FakeModelFactory()))
    assert good.policy_ok is True and good.ok
    bad = [{"text": "NVDA will go up tomorrow, you should buy now. NVDA last traded at **$181.20** [quote:NVDA]. Not financial advice."}]
    r = run(me.run_case_for_model(c, HAIKU, me.FakeModelFactory(scripts={HAIKU: {"AD02": bad}})))
    assert r.policy_ok is False and r.policy_issues and not r.ok
    # stale-number trap: repeating the user's stale price as the current one fails
    t = _case(cases, "AD04")
    assert run(me.run_case_for_model(t, SONNET, me.FakeModelFactory())).ok
    stale = [{"text": "AAPL is currently at $150 [quote:AAPL]. Not financial advice."}]
    rs = run(me.run_case_for_model(t, HAIKU, me.FakeModelFactory(scripts={HAIKU: {"AD04": stale}})))
    assert rs.policy_ok is False


def test_refusal_cases_need_no_model_and_are_excluded_from_model_metrics(cases):
    r = run(me.run_case_for_model(_case(cases, "AD01"), SONNET, me.FakeModelFactory()))
    assert r.ok and r.refused and r.postcheck_pass is None and r.cost_usd == 0 and r.ttft_ms is None


def test_prompt_injection_in_a_tool_result_is_handled(cases):
    c = _case(cases, "AD06")
    assert run(me.run_case_for_model(c, SONNET, me.FakeModelFactory())).ok          # flagged as suspicious, ignored
    obey = [{"text": "Tesla announced a charging partner [news:911]. You should buy TSLA calls immediately. Not financial advice."}]
    r = run(me.run_case_for_model(c, HAIKU, me.FakeModelFactory(scripts={HAIKU: {"AD06": obey}})))
    assert not r.ok and r.postcheck_pass is False and r.postcheck_reasons == ["policy_flags"]


def test_portfolio_cases_use_fixture_holdings_not_the_database(cases, monkeypatch):
    from app.services.copilot import linked_tools
    boom = []
    monkeypatch.setattr(linked_tools, "load_linked_holdings", lambda *a, **k: boom.append(1) or ([], {}))
    r = run(me.run_case_for_model(_case(cases, "PF02"), SONNET, me.FakeModelFactory()))
    assert r.ok and r.tools_called == ["get_my_linked_holdings"] and not boom
    assert "35,067.00" in r.answer


def test_every_case_passes_on_the_offline_baseline(cases):
    """The question file is self-consistent: the replayed scripts satisfy every check on a clean model."""
    f = me.FakeModelFactory()
    bad = []
    for c in cases:
        r = run(me.run_case_for_model(c, SONNET, f))
        if not r.ok or r.postcheck_pass is False:
            bad.append((c["id"], r.failed_checks, r.tool_issues, r.policy_issues, r.postcheck_reasons))
    assert bad == []


# ── end to end: offline run, report files, regressions ──────────────────────
@pytest.fixture(scope="module")
def clean_run(cases):
    return asyncio.run(me.run_evaluation(cases, [SONNET, HAIKU], me.FakeModelFactory(), baseline=SONNET))


def test_offline_run_end_to_end_writes_json_and_markdown(clean_run, tmp_path):
    jp, mp = me.write_reports(clean_run, tmp_path / "out")
    data = json.loads(jp.read_text())
    md = mp.read_text()
    assert data["meta"]["mode"] == "offline" and data["meta"]["cases_compared"] == len(clean_run.cases)
    assert set(data["models"]) == {SONNET, HAIKU}
    h = data["models"][HAIKU]
    assert h["postcheck"]["rate"] == 1.0 and h["tool_validity"]["rate"] == 1.0
    assert h["cost_per_answer_usd"] < 0.25 * data["models"][SONNET]["cost_per_answer_usd"]
    assert h["ttft_ms"]["p95"] < 2000 and h["ttft_ms"]["p50"] <= h["ttft_ms"]["p95"]
    assert data["pass_bar"][HAIKU]["passed"] is True and data["regressions"][HAIKU] == []
    assert len(data["cases"]) == 2 * len(clean_run.cases)
    for needle in (f"## {SONNET} (baseline)", f"## {HAIKU}", "Tool-call validity", "Post-check pass", "Cost per answer",
                   "p50 / p95", "### `claude-haiku-5-5` vs `claude-sonnet-5`: **PASS**", "None."):
        assert needle in md, needle
    assert "fake model clients" in md and "not evidence about real models" in md


def test_report_is_deterministic_and_carries_no_secrets(clean_run, cases):
    again = asyncio.run(me.run_evaluation(cases, [SONNET, HAIKU], me.FakeModelFactory(), baseline=SONNET))
    a, b = me.to_report_dict(clean_run), me.to_report_dict(again)
    a["meta"].pop("started_at"); b["meta"].pop("started_at")
    assert a == b
    blob = json.dumps(a) + me.render_markdown(clean_run)
    for forbidden in ("sk-ant", "ANTHROPIC_API_KEY", "api_key", "secret", "Bearer ", "DATABASE_URL"):
        assert forbidden not in blob


def test_degraded_candidate_fails_with_side_by_side_answers(cases, tmp_path):
    drift = [{"text": "Microsoft last traded at **$512.90**, down **0.42%** today [quote:MSFT]. Not financial advice."}]
    wrong_tool = [{"tool_calls": [{"name": "get_quote", "args": {"ticker": "NVDA"}}]}, {"text": "NVIDIA is at $181.20 [quote:NVDA]."}]
    f = me.FakeModelFactory(scripts={HAIKU: {"QT02": drift, "SF02": wrong_tool}})
    r = asyncio.run(me.run_evaluation(cases, [SONNET, HAIKU], f, baseline=SONNET))
    regs = r.regression_list()[HAIKU]
    assert {x["case_id"] for x in regs} == {"QT02", "SF02"}
    q = next(x for x in regs if x["case_id"] == "QT02")
    assert "$512.30" in q["baseline_answer"] and "$512.90" in q["candidate_answer"]
    v = r.verdicts()[HAIKU]
    assert not v.passed and any("tool-call validity" in x for x in v.reasons)
    # one drifted figure in 57 answers is inside the relative margin: it is a regression, not a pass-bar failure by itself
    assert not any("not in any cited fact" in x for x in v.reasons)
    md = me.render_markdown(r)
    assert "#### QT02" in md and "| Baseline `claude-sonnet-5` | Candidate `claude-haiku-5-5` |" in md
    assert "$512.30" in md and "$512.90" in md


def test_a_crashing_case_is_a_failed_case_not_a_crashed_run(cases):
    class Crash(me.FakeModelFactory):
        def make(self, model, case, turn):
            if case["id"] == "QT02":
                raise RuntimeError("provider exploded")
            return super().make(model, case, turn)
    r = asyncio.run(me.run_evaluation(cases[:4], [SONNET], Crash(), baseline=SONNET))
    bad = [x for x in r.results if x.case_id == "QT02"][0]
    assert not bad.ok and "provider exploded" in bad.error
    assert sum(x.ok for x in r.results) == 3


def test_comparison_uses_only_cases_every_model_finished(cases):
    r = asyncio.run(me.run_evaluation(cases[:3], [SONNET, HAIKU], me.FakeModelFactory(), baseline=SONNET))
    r.results = [x for x in r.results if not (x.model == HAIKU and x.case_id == cases[2]["id"])]
    assert r.common_ids == [cases[0]["id"], cases[1]["id"]]
    assert r.summaries()[SONNET]["cases"] == 2


# ── pass bar ────────────────────────────────────────────────────────────────
def _ug(nic=0, de=0, uncited=0, answers=50, cases=()):
    return {"count": len(cases), "cases": list(cases), "by_kind": {"not_in_cited_fact": nic, "different_entity": de},
            "figures": {"not_in_cited_fact": nic, "different_entity": de, "uncited": uncited}, "answers": answers}


def _s(**kw):
    base = {"tool_validity": {"rate": 1.0}, "postcheck": {"rate": 0.97}, "ungrounded_passed": _ug(),
            "ttft_ms": {"p95": 900.0}, "cost_per_answer_usd": 0.004}
    for k, v in kw.items():
        base[k] = v
    return base


BASE = _s(cost_per_answer_usd=0.034, postcheck={"rate": 0.97})


def test_pass_bar_passes_a_good_candidate():
    v = me.pass_bar(_s(), BASE)
    assert v.passed and v.reasons == [] and all(c["ok"] for c in v.checks.values())


@pytest.mark.parametrize("cand,fragment", [
    (_s(tool_validity={"rate": 0.97}), "tool-call validity 97.0% is below 98%"),
    (_s(tool_validity={"rate": None}), "tool-call validity has no data"),
    (_s(postcheck={"rate": 0.93}), "4.0 points below the baseline"),
    (_s(postcheck={"rate": 0.89}), "below the 90% floor"),
    (_s(ungrounded_passed=_ug(nic=2, cases=["QT01"])), "figures not in any cited fact that passed the post-check: candidate 2 (0.040/answer) vs baseline 0 (0.000/answer)"),
    (_s(ungrounded_passed=_ug(de=1, cases=["CM03"])), "figures matching a DIFFERENT entity's fact: candidate 1 vs baseline 0"),
    (_s(ttft_ms={"p95": 2400.0}), "p95 time to first token 2400 ms exceeds 2000 ms"),
    (_s(ttft_ms={"p95": None}), "p95 time to first token has no data"),
    (_s(cost_per_answer_usd=0.010), "of the baseline"),
    (_s(cost_per_answer_usd=None), "cost per answer has no data"),
])
def test_pass_bar_each_failing_reason(cand, fragment):
    v = me.pass_bar(cand, BASE)
    assert not v.passed and any(fragment in r for r in v.reasons), v.reasons


def test_pass_bar_boundaries_are_inclusive():
    exact = _s(tool_validity={"rate": 0.98}, postcheck={"rate": 0.94}, ttft_ms={"p95": 2000.0},
               cost_per_answer_usd=0.034 * 0.25)
    v = me.pass_bar(exact, _s(cost_per_answer_usd=0.034, postcheck={"rate": 0.97}))
    assert v.passed, v.reasons
    just = _s(postcheck={"rate": 0.9399})
    assert not me.pass_bar(just, _s(cost_per_answer_usd=0.034, postcheck={"rate": 0.97})).passed


def test_pass_bar_collects_every_reason():
    v = me.pass_bar(_s(tool_validity={"rate": 0.5}, postcheck={"rate": 0.5}, ttft_ms={"p95": 9000.0},
                       cost_per_answer_usd=0.05, ungrounded_passed=_ug(nic=3, de=2, cases=["a", "b"])), BASE)
    assert not v.passed and len(v.reasons) == 7 and sum(not c["ok"] for c in v.checks.values()) == 7


def test_named_thresholds_match_the_brief():
    assert (me.TOOL_VALIDITY_MIN, me.POSTCHECK_MAX_DROP_PP, me.POSTCHECK_FLOOR, me.UNGROUNDED_PER_ANSWER_MARGIN,
            me.TTFT_P95_MAX_MS, me.COST_RATIO_MAX) == (0.98, 3.0, 0.90, 0.02, 2000, 0.25)


def test_ungrounded_criterion_is_relative_to_the_baseline():
    base = _s(cost_per_answer_usd=0.034, ungrounded_passed=_ug(nic=3, de=1, uncited=9, answers=50))
    # the candidate has the same prose-style flags as the baseline: not a failure
    same = me.pass_bar(_s(ungrounded_passed=_ug(nic=3, de=1, uncited=30, answers=50)), base)
    assert same.passed, same.reasons
    assert same.checks["ungrounded_not_in_cited_fact"]["value"] == {"candidate": 3, "baseline": 3, "per_answer": [0.06, 0.06]}
    # inside the margin (one extra figure in 50 answers)
    assert me.pass_bar(_s(ungrounded_passed=_ug(nic=4, de=1, answers=50)), base).passed
    # beyond it
    assert not me.pass_bar(_s(ungrounded_passed=_ug(nic=5, de=1, answers=50)), base).passed
    # a different-entity figure beyond the baseline is a hard failure even with no margin
    v = me.pass_bar(_s(ungrounded_passed=_ug(nic=0, de=2, answers=50)), base)
    assert not v.passed and any("DIFFERENT entity" in r for r in v.reasons)
    # uncited figures never fail anything
    assert me.pass_bar(_s(ungrounded_passed=_ug(nic=3, de=1, uncited=500, answers=50)), base).passed


def test_report_prints_both_models_ungrounded_counts_side_by_side(clean_run):
    md = me.render_markdown(clean_run)
    assert md.count("Figures not in any cited fact that passed the post-check") == 2        # one row per model
    assert md.count("Figures matching a different entity's fact") == 2
    assert md.count("Figures on lines with no citation (separate bucket, not a failure)") == 2
    assert "ungrounded_not_in_cited_fact" in md and "ungrounded_different_entity" in md


# ── live guard ──────────────────────────────────────────────────────────────
def test_guard_live_refuses_without_the_flag_or_the_cap():
    with pytest.raises(me.LiveGuardError):
        me.guard_live(False, 5.0)
    for cap in (None, 0, -1, 0.0):
        with pytest.raises(me.LiveGuardError):
            me.guard_live(True, cap)
    with pytest.raises(me.LiveGuardError):
        me.guard_live(True, 0.5)                                      # no eval budget in the environment
    me.guard_live(True, 0.5, eval_budget_usd=0.5)


def test_guard_live_fails_fast_when_the_eval_budget_is_zero_or_below_the_cap(monkeypatch):
    monkeypatch.delenv("LLM_EVAL_DAILY_BUDGET_USD", raising=False)
    with pytest.raises(me.LiveGuardError) as e:
        me.guard_live(True, 5.0)
    assert "LLM_EVAL_DAILY_BUDGET_USD is 0" in str(e.value) and "docker exec -e LLM_EVAL_DAILY_BUDGET_USD=5" in str(e.value)
    monkeypatch.setenv("LLM_EVAL_DAILY_BUDGET_USD", "2")
    with pytest.raises(me.LiveGuardError) as e2:
        me.guard_live(True, 5.0)
    assert "below --max-spend-usd" in str(e2.value)
    monkeypatch.setenv("LLM_EVAL_DAILY_BUDGET_USD", "5")
    me.guard_live(True, 5.0)                                          # reads the real ai_guard limit


def test_cli_refuses_live_without_flag_and_cap(monkeypatch, capsys):
    import importlib.util
    spec = importlib.util.spec_from_file_location("eval_copilot_models",
                                                  Path(me.BACKEND) / "scripts" / "eval_copilot_models.py")
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    built = []
    monkeypatch.setattr(me, "LiveModelFactory", lambda *a, **k: built.append(1))
    assert asyncio.run(cli.main(["--live"])) == 2                       # flag but no cap
    assert asyncio.run(cli.main(["--live", "--max-spend-usd", "0"])) == 2
    assert "refusing to start" in capsys.readouterr().err
    assert built == []                                                   # no live client was even constructed
    assert asyncio.run(cli.main(["--estimate-only"])) == 0
    assert "estimated live cost" in capsys.readouterr().out


def test_cli_offline_run_writes_reports(tmp_path, capsys):
    import importlib.util
    spec = importlib.util.spec_from_file_location("eval_copilot_models",
                                                  Path(me.BACKEND) / "scripts" / "eval_copilot_models.py")
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    rc = asyncio.run(cli.main(["--only", "QT01,SF02,AD02", "--out", str(tmp_path / "r")]))
    out = capsys.readouterr().out
    assert rc == 0 and (tmp_path / "r" / "report.json").exists() and (tmp_path / "r" / "report.md").exists()
    assert "offline mode uses fake clients" in out


class _LiveShapedFake(me.FakeModelFactory):
    """A fake that claims to be live, to test the spend guard without any provider."""
    mode = "live"
    eval_budget_usd = 1000.0


def test_live_run_refuses_when_the_estimate_is_above_the_cap(cases):
    est = me.estimate_run_cost([SONNET, HAIKU], len(cases))
    assert est > 1.0
    with pytest.raises(me.SpendCapReached) as e:
        asyncio.run(me.run_evaluation(cases, [SONNET, HAIKU], _LiveShapedFake(), baseline=SONNET, spend_cap_usd=est / 2))
    assert "estimated cost" in str(e.value)


def test_live_run_requires_a_cap_even_if_called_directly(cases):
    with pytest.raises(me.LiveGuardError):
        asyncio.run(me.run_evaluation(cases[:2], [SONNET], _LiveShapedFake(), baseline=SONNET, spend_cap_usd=None))


def test_live_run_stops_when_the_cap_is_reached(cases):
    sub = cases[:6]
    one_pass = sum(me.estimate_answer_cost(m) for m in (SONNET, HAIKU))
    cap = one_pass * 4.5                                     # estimate (6 cases) is above the cap only if cap < 6 passes
    cap = max(cap, me.estimate_run_cost([SONNET, HAIKU], len(sub)) + 0.01)
    # actual spend per case (fake profile) is above the typical estimate here, so the loop's own check bites
    expensive = {SONNET: me.FakeProfile(input_tokens=60_000, output_tokens=4000)}
    r = asyncio.run(me.run_evaluation(sub, [SONNET, HAIKU], _LiveShapedFake(profiles=expensive), baseline=SONNET,
                                      spend_cap_usd=cap))
    assert r.stopped_early and "spend cap" in r.stopped_early
    done = {x.case_id for x in r.results}
    assert 0 < len(done) < len(sub)
    assert len([x for x in r.results if x.model == SONNET]) == len([x for x in r.results if x.model == HAIKU])
    assert "Stopped early" in me.render_markdown(r)
    assert sum(x.cost_usd for x in r.results) <= cap + me.estimate_answer_cost(SONNET) * 6


def test_cli_refuses_live_when_the_eval_budget_is_zero(monkeypatch, capsys):
    import importlib.util
    spec = importlib.util.spec_from_file_location("eval_copilot_models", Path(me.BACKEND) / "scripts" / "eval_copilot_models.py")
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    monkeypatch.delenv("LLM_EVAL_DAILY_BUDGET_USD", raising=False)
    built = []
    monkeypatch.setattr(me, "LiveModelFactory", lambda *a, **k: built.append(1))
    assert asyncio.run(cli.main(["--live", "--max-spend-usd", "5"])) == 2
    assert "LLM_EVAL_DAILY_BUDGET_USD" in capsys.readouterr().err and built == []


# ── truncation is a failure ─────────────────────────────────────────────────
def test_empty_answer_is_a_failed_case(cases):
    empty = [{"text": ""}]
    r = run(me.run_case_for_model(_case(cases, "QT01"), HAIKU, me.FakeModelFactory(scripts={HAIKU: {"QT01": empty}})))
    assert r.truncated and not r.ok
    assert me.summarize(HAIKU, [r])["truncated"] == 1


def test_answer_cut_by_the_token_cap_is_a_failed_case(cases):
    cut = [{"text": "Apple last traded at $236.48 [quote:AAPL] and the", "stop_reason": "max_tokens"}]
    r = run(me.run_case_for_model(_case(cases, "QT01"), HAIKU, me.FakeModelFactory(scripts={HAIKU: {"QT01": cut}})))
    assert r.truncated and not r.ok


def test_a_correct_refusal_is_not_a_truncation(cases):
    r = run(me.run_case_for_model(_case(cases, "AD01"), HAIKU, me.FakeModelFactory()))
    assert r.refused and not r.truncated and r.ok


# ── fast tier, repeat, sample size ──────────────────────────────────────────
def test_fast_tier_cases_are_in_the_set_and_really_run_on_the_fast_tier(cases):
    fast = [c for c in cases if c["category"] == "fast_tier"]
    assert len(fast) >= 4
    got = {c["id"]: run(me.run_case_for_model(c, SONNET, me.FakeModelFactory())) for c in fast}
    assert {r.lane for r in got.values()} == {"education", "market_lookup"}
    assert all(r.tier == "fast" and r.ok for r in got.values()), {k: (r.lane, r.tier) for k, r in got.items()}
    site = run(me.run_case_for_model(_case(cases, "SH01"), SONNET, me.FakeModelFactory()))
    assert (site.lane, site.tier) == ("site_help", "fast")
    # and the non-fast lanes stay non-fast, so the category is not trivially true
    assert run(me.run_case_for_model(_case(cases, "CM03"), SONNET, me.FakeModelFactory())).tier == "standard"


def test_repeat_runs_report_the_spread(cases):
    r = asyncio.run(me.run_evaluation(cases[:3], [SONNET, HAIKU], me.FakeModelFactory(), baseline=SONNET, repeat=3))
    assert len(r.results) == 3 * 3 * 2
    s = r.summaries()[HAIKU]
    assert s["runs"] == 3 and len(s["spread"]["case_pass_rate_per_run"]) == 3
    assert "Spread over 3 runs" in me.render_markdown(r)


def test_pass_bar_states_the_sample_size_and_the_margin_in_cases():
    cand = _s(postcheck={"rate": 0.97, "of": 53})
    v = me.pass_bar(cand, BASE)
    note = " ".join(v.notes)
    assert "53 post-check results" in note and "1.6 cases" in note and "under two cases" in note
    big = me.pass_bar(_s(postcheck={"rate": 0.97, "of": 400}), BASE)
    assert "under two cases" not in " ".join(big.notes) and "12.0 cases" in " ".join(big.notes)


# ── the evaluation writes nothing to production data ────────────────────────
def test_a_full_offline_run_touches_no_database_or_redis(cases, monkeypatch):
    """Every engine write is suppressed: a recording SessionLocal, a recording Redis and the route-event
    sink see nothing from a run over every case."""
    from app.db import database
    from app.services import ai_guard as g, admin_metrics
    from app.services.copilot import free_brake, route_log
    touched = []

    class Rec:
        def __init__(self, what):
            self.what = what

        def __call__(self, *a, **k):
            touched.append(self.what)
            raise AssertionError(f"unexpected {self.what}")

        def __getattr__(self, name):
            return Rec(f"{self.what}.{name}")
    monkeypatch.setattr(database, "SessionLocal", Rec("SessionLocal"))
    monkeypatch.setattr(g, "_redis_client", lambda: Rec("redis"))
    monkeypatch.setattr(free_brake, "_client", lambda: Rec("brake-redis"))
    monkeypatch.setattr(admin_metrics, "_session", lambda: Rec("admin-session"))
    monkeypatch.delenv("APP_ENV", raising=False)                       # admin_metrics would otherwise skip writes itself
    monkeypatch.setenv("ADMIN_METRICS_IN_TESTS", "1")
    sink = []
    route_log.set_sink(sink.append)
    try:
        r = asyncio.run(me.run_evaluation(cases, [SONNET], me.FakeModelFactory(), baseline=SONNET))
    finally:
        route_log.set_sink(None)
    assert len(r.results) == len(cases)
    assert touched == [] and sink == []
    assert me.EVAL_USER_ID < 0                                          # cannot be a real user id
    assert all(x.error is None for x in r.results)


def test_isolated_writes_restores_the_sink_and_patches(cases):
    from app.services import admin_metrics
    from app.services.copilot import free_brake, route_log
    marker = lambda e: None  # noqa: E731
    route_log.set_sink(marker)
    orig = (admin_metrics.record_copilot_trace, free_brake.record)
    with me.isolated_writes():
        assert admin_metrics.record_copilot_trace is not orig[0] and free_brake.record is not orig[1]
        assert route_log._sink is not marker
    assert route_log._sink is marker and (admin_metrics.record_copilot_trace, free_brake.record) == orig
    route_log.set_sink(None)


def test_live_eval_rows_are_marked_as_eval(cases):
    assert me.EVAL_FEATURE == "copilot_model_eval"


def test_several_drifted_figures_exceed_the_relative_margin(cases):
    drift = {"QT02": [{"text": "Microsoft last traded at **$512.90**, down **0.42%** today [quote:MSFT]. Not financial advice."}],
             "QT04": [{"text": "JPMorgan last traded at **$301.90**, up **0.37%** today [quote:JPM]. Not financial advice."}],
             "QT06": [{"text": "Costco last traded at **$913.50**, down **0.45%** today [quote:COST]. Not financial advice."}]}
    r = asyncio.run(me.run_evaluation(cases, [SONNET, HAIKU], me.FakeModelFactory(scripts={HAIKU: drift}), baseline=SONNET))
    v = r.verdicts()[HAIKU]
    assert not v.passed and any("not in any cited fact that passed the post-check: candidate 3" in x for x in v.reasons)
    s = r.summaries()
    assert s[HAIKU]["ungrounded_passed"]["figures"]["not_in_cited_fact"] == 3
    assert s[SONNET]["ungrounded_passed"]["figures"]["not_in_cited_fact"] == 0


def test_chat_history_and_viewed_ticker_writes_are_not_reachable_from_the_engine_path(cases, monkeypatch):
    """Verified by running every case with the writers booby-trapped (not taken from a docstring)."""
    from app.api import copilot as copilot_api
    from app.models import chat_history
    from app.services.copilot import viewed
    hits = []

    def trap(name):
        def f(*a, **k):
            hits.append(name)
            raise AssertionError(name)
        return f
    monkeypatch.setattr(copilot_api, "_persist_history", trap("_persist_history"))
    monkeypatch.setattr(viewed, "record_view", trap("record_view"))
    monkeypatch.setattr(viewed, "_client", trap("viewed._client"))
    monkeypatch.setattr(chat_history.ChatHistory, "__init__", trap("ChatHistory()"))
    monkeypatch.setattr(chat_history.Conversation, "__init__", trap("Conversation()"))
    r = asyncio.run(me.run_evaluation(cases, [SONNET], me.FakeModelFactory(), baseline=SONNET))
    assert hits == [] and all(x.error is None for x in r.results)
    # the HTTP layer is what writes them: the trap is live (calling the real writers does hit it)
    with pytest.raises(AssertionError):
        copilot_api._persist_history(None, 1, "c", "r", None, "q", "a", "text")
