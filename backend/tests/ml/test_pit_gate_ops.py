"""PIT gate run + MLOps: reported statistics, the composite, forced robustness,
experiment records, the shadow scorer, the CI invariants and the tracking API."""
from __future__ import annotations

import json

import numpy as np
import pandas as pd
import pytest

from ml import ci_gate, experiments, gate_stats as gs
from ml import gate_pipeline as gp
from ml import shadow_scorer


# ── statistics ───────────────────────────────────────────────────────────────

def test_holm_is_monotone_and_capped():
    adj = gs.holm({"a": 0.01, "b": 0.04, "c": 0.03})
    assert adj["a"] == pytest.approx(0.03)
    assert adj["c"] == pytest.approx(0.06) and adj["b"] == pytest.approx(0.06)   # monotone step-down
    assert gs.holm({"a": 0.9, "b": 0.8})["a"] == 1.0


def test_univariate_ic_finds_a_planted_feature():
    rng = np.random.default_rng(3)
    dates = pd.bdate_range("2020-01-01", periods=200)
    n = 50
    df = pd.DataFrame({"date": np.repeat(dates, n), "good": rng.normal(size=200 * n), "noise": rng.normal(size=200 * n)})
    df["target_h20"] = 0.3 * df["good"] + rng.normal(size=len(df))
    t = gs.univariate_ic(df, ["noise", "good"]).set_index("feature")
    assert t.loc["good", "mean_ic"] > 0.2 and t.loc["good", "t"] > 5
    assert abs(t.loc["noise", "t"]) < 3 and t.loc["good", "n_dates"] == 10


def test_deflated_sharpe_penalizes_more_trials():
    rng = np.random.default_rng(0)
    r = rng.normal(0.01, 0.04, 120)
    one, many = gs.deflated_sharpe(r, 1), gs.deflated_sharpe(r, 100, sr_var_trials=0.01)
    assert one["dsr"] > many["dsr"]
    assert 0 <= many["dsr"] <= 1
    assert gs.deflated_sharpe([0.1] * 5, 3)["dsr"] is None           # too short


def test_ff5_residual_removes_factor_exposure():
    """A stock that is 1.5 x the market factor has ~zero residual forward return."""
    rng = np.random.default_rng(1)
    dates = pd.bdate_range("2020-01-01", periods=400)
    f = pd.DataFrame({"date": dates, "mkt_rf": rng.normal(0, 0.01, 400), "smb": rng.normal(0, 0.005, 400),
                      "hml": rng.normal(0, 0.005, 400), "rmw": rng.normal(0, 0.004, 400),
                      "cma": rng.normal(0, 0.004, 400), "rf": 0.0001})
    r = f["rf"] + 1.5 * f["mkt_rf"]
    px = pd.DataFrame({"A": 100 * np.cumprod(1 + r.to_numpy())}, index=dates)
    res = gs.ff5_residual_forward(px, f, horizon=20, window=252, min_obs=200)
    assert len(res) > 50
    assert res["target_ff5"].abs().max() < 1e-6


def test_ff5_residual_betas_use_only_the_past():
    rng = np.random.default_rng(2)
    dates = pd.bdate_range("2020-01-01", periods=400)
    f = pd.DataFrame({"date": dates, **{c: rng.normal(0, 0.01, 400) for c in gs.FACTORS}, "rf": 0.0})
    a = pd.DataFrame({"A": 100 * np.cumprod(1 + rng.normal(0, 0.01, 400))}, index=dates)
    b = a.copy()
    b.iloc[350:] *= 1.5                                      # change only the far future
    ra = gs.ff5_residual_forward(a, f).set_index("date")["target_ff5"]
    rb = gs.ff5_residual_forward(b, f).set_index("date")["target_ff5"]
    early = ra.index[ra.index < dates[300]]
    pd.testing.assert_series_equal(ra.loc[early], rb.loc[early])


# ── composite + robustness ───────────────────────────────────────────────────

def test_composite_uses_same_date_ranks_and_signs():
    df = pd.DataFrame({"date": ["d1"] * 3 + ["d2"] * 3, "a": [1, 2, 3, 30, 20, 10], "b": [np.nan] * 6})
    s = gp.composite_score(df, (("a", 1), ("b", -1)))
    assert s[2] > s[1] > s[0] and s[3] > s[4] > s[5]       # a ranked per date; b missing = neutral
    s2 = gp.composite_score(df, (("a", -1),))
    assert s2[0] > s2[2]


def test_pit_variants_are_preregistered_and_eligible():
    vs = gp.pit_variants()
    assert [v.name for v in vs] == ["pit_ohlcv", "pit_fund", "pit_full", "pit_full_mn", "pit_composite",
                                    "pit_ensemble"]
    assert all(v.eligible for v in vs)
    assert gp.ROBUSTNESS_PLANS["pit5x3"]["seed_sets"].__len__() == 5
    assert gp.ROBUSTNESS_PLANS["pit5x3"]["fold_offsets"] == [0, 21, 42]
    assert gp.p9.GATE_THRESHOLDS["promo_min_ic"] == 0.03 and gp.p9.GATE_THRESHOLDS["promote_threshold"] == 8


@pytest.fixture(scope="module")
def ci_run(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("ci")
    pdir = ci_gate.synthetic_panel(tmp / "store", n_sym=40, n_days=1100, seed=1)
    cfg = gp.WFConfig(train_min=504, n_jobs=1, n_estimators=20, train_every=5)
    res = gp.run_pipeline(source="pit", sectors_path=None, spy_path=None, out_dir=str(tmp / "out"),
                          panel_path=str(pdir), variants=[v for v in gp.pit_variants()
                                                          if v.name in ("pit_ohlcv", "pit_composite")],
                          cfg=cfg, robustness_plan={"seed_sets": [(42,), (1,)], "fold_offsets": [0, 21]},
                          force_robustness=True, n_trials_cumulative=40, top_k=5)
    return tmp, pdir, res


def test_forced_robustness_runs_everything_but_keeps_the_verdict_rule(ci_run):
    _, _, res = ci_run
    rob, rec = res["robustness"], res["record"]
    assert rob["n_runs"] == 4 and rob["forced"]
    assert all(len(r["gate_vector"]) == 10 for r in rob["runs"])
    if rob["primary_note"]:                                   # primary failed -> can never be robust
        assert rec["robust"] is False and rec["verdict"] == "NOT_READY"
    assert rec["deployed"] is False


def test_reported_stats_present_and_not_gated(ci_run):
    tmp, _, res = ci_run
    rep = res["reported_stats"]["by_variant"]
    assert set(rep) == {"pit_ohlcv", "pit_composite"}
    for r in rep.values():
        assert 0 <= r["ic_p_holm"] <= 1 and "dsr_run" in r and "dsr_cumulative" in r
    assert "Reported statistics (not gated)" in (tmp / "out" / "gate_report.md").read_text()


def test_ci_invariants_pass_on_a_clean_run_and_catch_leaks(ci_run):
    _, pdir, res = ci_run
    assert ci_gate.check(res, None, pdir) == []
    bad = json.loads(json.dumps(res, default=str))
    bad["summaries"][0]["placebo_ic"] = 0.2
    bad["summaries"][0]["backtest"] = res["summaries"][0]["backtest"]
    assert any("leaking" in e for e in ci_gate.check(bad, None, pdir))
    assert any("pinned" in e for e in ci_gate.check(res, "0" * 64, pdir))


def test_experiment_record_has_lineage(ci_run, tmp_path):
    _, _, res = ci_run
    rec = experiments.build_record(res, source="ci_synthetic")
    assert rec["id"].startswith("gate-") and len(rec["id"]) <= 64
    assert rec["panel_sha256"] and len(rec["gate_vector"]) == 10
    assert set(rec["variants"]) == {"pit_ohlcv", "pit_composite"}
    assert rec["seeds"] and rec["features"]
    rid = experiments.record_gate_run(res, out_dir=str(tmp_path), source="ci_synthetic")
    assert json.loads((tmp_path / "experiment.json").read_text())["id"] == rid


def test_experiment_upsert_into_sqlite(ci_run):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from app.models.ml_experiment import ML_EXPERIMENT_TABLES, MLExperiment
    from scripts.create_ml_experiments_tables import migrate
    eng = create_engine("sqlite://")
    migrate(eng)
    migrate(eng)                                              # idempotent
    SL = sessionmaker(bind=eng)
    rec = experiments._jsonable(experiments.build_record(ci_run[2]))
    experiments.upsert_db(rec, SL)
    experiments.upsert_db(rec, SL)
    s = SL()
    assert s.query(MLExperiment).count() == 1
    assert s.get(MLExperiment, rec["id"]).gate_vector == rec["gate_vector"]
    assert len(ML_EXPERIMENT_TABLES) == 3


# ── shadow scorer ────────────────────────────────────────────────────────────

def test_shadow_scorer_scores_live_rows_and_fills_ic_later(ci_run, tmp_path):
    _, pdir, _ = ci_run
    panel = pd.read_parquet(pdir / "panel.parquet")
    last = panel["date"].max()
    live = panel[panel["date"] == last].drop(columns=[gp.TARGET_COL])
    live.to_parquet(pdir / "live.parquet", index=False)
    spec = next(v for v in gp.pit_variants() if v.name == "pit_composite")
    sc = shadow_scorer.fit_and_score(panel, live, spec)
    assert len(sc) == live["symbol"].nunique() and sc.attrs["score_date"] == str(last.date())
    # a score date whose forward window has closed (it is labelled in the panel) gets a realized IC
    d = panel["date"].sort_values().unique()[-30]
    past = panel[panel["date"] == d][["symbol"]].assign(score=lambda x: np.arange(len(x)))
    r = shadow_scorer.realized_ic(panel, past, str(pd.Timestamp(d).date()))
    assert r is not None and -1 <= r["ic"] <= 1 and r["horizon"] == 20
    out = shadow_scorer.run(str(pdir), "pit_composite", str(tmp_path), post=False)
    assert out["eligible_to_show"] is False and out["n_scored"] > 0


# ── tracking API ────────────────────────────────────────────────────────────

def test_internal_tracking_endpoints_require_secret_and_upsert(monkeypatch, tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool
    from app.api import ml_runs
    from app.db.database import Base, get_db
    from app.models.ml_experiment import ML_EXPERIMENT_TABLES, MLExperiment, MLShadowIC
    from app.services import mlops_status

    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(bind=eng, tables=[m.__table__ for m in ML_EXPERIMENT_TABLES])
    SL = sessionmaker(bind=eng)
    app = FastAPI()
    app.include_router(ml_runs.internal_router, prefix="/api/v1")
    def _db():
        s = SL()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = _db
    monkeypatch.setattr(ml_runs, "_get_callback_secret", lambda: "s3cret")
    c = TestClient(app)
    rec = {"id": "gate-20261128T000000-abcdef12-123456", "source": "ci_small", "best_variant": "pit_composite",
           "gate_vector": [True] * 7 + [False] * 3, "gates_passed": 7, "verdict": "NOT_READY", "mean_ic": 0.01}
    assert c.post("/api/v1/internal/ml/experiments", json=rec).status_code == 401
    h = {"X-ML-Callback-Secret": "s3cret"}
    assert c.post("/api/v1/internal/ml/experiments", json=rec, headers=h).status_code == 200
    assert c.post("/api/v1/internal/ml/experiments", json={**rec, "mean_ic": 0.02}, headers=h).status_code == 200
    s = SL()
    assert s.query(MLExperiment).count() == 1 and s.get(MLExperiment, rec["id"]).mean_ic == 0.02
    r = c.post("/api/v1/internal/ml/shadow", headers=h, json={
        "model_id": "pit_composite@x", "scores": [{"score_date": "2026-11-27", "symbol": "AAPL", "score": 0.7}],
        "ic": [{"score_date": "2026-10-01", "horizon": 20, "ic": 0.05, "n_names": 900}]})
    assert r.json() == {"status": "accepted", "scores": 1, "ic": 1}
    assert s.query(MLShadowIC).count() == 1
    ex = mlops_status.gate_experiments(SL())
    assert ex["source"] == "postgres" and ex["experiments"][0]["gates_passed"] == 7
    sh = mlops_status.shadow_status(SL())
    assert sh["model_id"] == "pit_composite@x" and sh["series"][0]["ic"] == 0.05


def test_experiments_fall_back_to_committed_candidate(monkeypatch):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from app.db.database import Base
    from app.models.ml_experiment import ML_EXPERIMENT_TABLES
    from app.services import mlops_status
    eng = create_engine("sqlite://")
    Base.metadata.create_all(bind=eng, tables=[m.__table__ for m in ML_EXPERIMENT_TABLES])
    ex = mlops_status.gate_experiments(sessionmaker(bind=eng)())
    assert ex["source"] == "committed" and ex["experiments"][0]["verdict"] == "NOT_READY"
    assert len(ex["experiments"][0]["gate_vector"]) == 10
    sh = mlops_status.shadow_status(sessionmaker(bind=eng)())
    assert sh["status"] == "empty" and "3 months" in sh["empty_reason"]
