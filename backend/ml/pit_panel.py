"""Build a versioned point-in-time research panel from the offline store.

    cd backend
    python -m ml.pit_panel --root <pit_store> --top-n 1000 --start 2011-01-01 [--sample-symbols 0]

Steps (all point in time):
1. prices -> monthly liquidity universe (``pit_features.pit_universe``): top N by
   trailing 63-day median dollar volume, price >= $3, >= 1 year of history; one
   ticker per CIK (the first SEC lists, i.e. the primary share class).
2. OHLCV features (``gate_pipeline.compute_features``) on dividend-adjusted
   closes + the raw forward 20-day log return target.
3. FSDS filing snapshots -> fundamentals / SUE / value; Form 4 -> insider
   flows; 13F -> breadth change; Lazy Prices if the ``lang`` store has rows.
4. Writes ``panels/<id>/panel.parquet`` + ``meta.json`` (sha256, features,
   universe rule, coverage report incl. survivorship), plus ``spy.parquet``
   and ``sectors.json`` for the gate pipeline.
"""
from __future__ import annotations

import argparse
import json
import logging
import time
from pathlib import Path
from typing import Optional

import numpy as np
import pandas as pd

from ml import gate_pipeline as gp
from ml import pit_features as pf
from ml.pit_store import PitStore, save_panel

logger = logging.getLogger("ml.pit_panel")


def load_prices(store: PitStore, symbols: Optional[list[str]] = None) -> pd.DataFrame:
    keys = symbols or store.keys("prices")
    frames = []
    for k in keys:
        p = store.path("prices", k)
        if not p.exists():
            continue
        d = pd.read_parquet(p, columns=["date", "close", "adj_close", "raw_close", "volume"])
        d["symbol"] = k
        frames.append(d)
    df = pd.concat(frames, ignore_index=True)
    df["date"] = pd.to_datetime(df["date"])
    for c in ("close", "adj_close", "raw_close", "volume"):
        df[c] = df[c].astype("float64")
    return df


def ticker_map(store: PitStore) -> tuple[dict[str, str], pd.DataFrame]:
    t = pd.read_csv(store.root / "sec_listed_tickers.csv", dtype=str, keep_default_na=False)   # "NA" is a ticker
    primary = t.drop_duplicates("cik", keep="first")          # SEC lists the primary class first
    return dict(zip(primary["ticker"], primary["cik"])), t


# Not operating companies: commodity / currency trusts and unit investment trusts file
# 10-Ks too (GLD, SLV, SPY's trust); they are excluded from the stock universe.
EXCLUDE_SIC = {6221, 6726}


def load_subs(store: PitStore) -> pd.DataFrame:
    return pd.concat([pd.read_parquet(store.path("fsds/sub", k)) for k in store.keys("fsds/sub")],
                     ignore_index=True)


def operating_ciks(sub: pd.DataFrame) -> set[str]:
    s = sub[sub["form"].isin(["10-K", "10-Q", "20-F", "40-F"])]
    bad = set(s.loc[s["sic"].isin(EXCLUDE_SIC), "cik"])
    return set(s["cik"]) - bad


def load_fsds(store: PitStore, ciks: set[str]) -> tuple[pd.DataFrame, pd.DataFrame]:
    subs, nums = [], []
    for k in store.keys("fsds/sub"):
        s = pd.read_parquet(store.path("fsds/sub", k))
        subs.append(s)
        s = s[s["cik"].isin(ciks)]
        n = pd.read_parquet(store.path("fsds/num", k))
        if "adsh" not in n.columns or s.empty:          # 2009q1: XBRL had not started, no facts
            continue
        n = n[["adsh", "tag", "ddate", "qtrs", "value"]]
        nums.append(n[n["adsh"].isin(set(s["adsh"]))])
    return pd.concat(subs, ignore_index=True), pd.concat(nums, ignore_index=True)


def ff5_daily(store: PitStore) -> Optional[pd.DataFrame]:
    """Kenneth R. French daily 5 factors (decimal), cached in the store."""
    p = store.root / "ff5_daily.parquet"
    if p.exists():
        return pd.read_parquet(p)
    try:
        from app.services.public_data.macro import FF5_URL
        from ml.pit_backfill import make_fetcher
        import io
        import zipfile
        raw = make_fetcher(store).get(FF5_URL, ttl_h=24 * 7, accept="*/*")
        z = zipfile.ZipFile(io.BytesIO(raw))
        txt = z.read(z.namelist()[0]).decode("latin-1").splitlines()
        hi = next(i for i, l in enumerate(txt) if l.replace(" ", "").startswith(",Mkt-RF"))
        rows = []
        for l in txt[hi + 1:]:
            q = [x.strip() for x in l.split(",")]
            if len(q[0]) != 8 or not q[0].isdigit():
                break
            rows.append([pd.Timestamp(q[0])] + [float(x) / 100 for x in q[1:7]])
        df = pd.DataFrame(rows, columns=["date", "mkt_rf", "smb", "hml", "rmw", "cma", "rf"])
        df.to_parquet(p, index=False)
        return df
    except Exception as e:   # factors are only needed for a reported (not gated) statistic
        logger.warning("FF5 factors unavailable: %s", e)
        return None


def build(store: PitStore, *, top_n: int = 1000, start: str = "2011-01-01", end: Optional[str] = None,
          sample_symbols: int = 0, seed: int = 0, panel_id: Optional[str] = None, progress=print) -> dict:
    t0 = time.time()
    cik_by_sym, tick_all = ticker_map(store)
    op = operating_ciks(load_subs(store))
    cik_by_sym = {s: c for s, c in cik_by_sym.items() if c in op}      # SEC 10-K/10-Q filers only
    prices = load_prices(store)
    prices = prices[prices["symbol"].isin(set(cik_by_sym) | {"SPY"})]
    spy = prices[prices["symbol"] == "SPY"].set_index("date")["adj_close"].rename("Close").to_frame()
    prices = prices[prices["symbol"] != "SPY"]
    progress(f"prices: {prices['symbol'].nunique()} symbols, {len(prices):,} rows")
    uni = pf.pit_universe(prices, top_n=top_n)
    uni = uni[uni["date"] >= pd.Timestamp(start)]
    if end:
        uni = uni[uni["date"] <= pd.Timestamp(end)]
    if sample_symbols:
        rng = np.random.default_rng(seed)
        keep = set(rng.choice(sorted(uni["symbol"].unique()), size=sample_symbols, replace=False))
        uni = uni[uni["symbol"].isin(keep)]
    syms = sorted(uni["symbol"].unique())
    progress(f"universe: {len(syms)} distinct names, {len(uni):,} rows ({time.time() - t0:.0f}s)")

    px = prices[prices["symbol"].isin(set(syms))]
    ohlcv = px.rename(columns={"close": "close_split"}).rename(columns={"adj_close": "close"})
    ohlcv = ohlcv[["symbol", "date", "close", "volume"]].assign(open=np.nan, high=np.nan, low=np.nan)
    ciks = {cik_by_sym[s] for s in syms}
    sub, num = load_fsds(store, ciks)
    sic = (sub.sort_values("available_at").drop_duplicates("cik", keep="last").set_index("cik")["sic"])
    sector_map = {s: pf.sector_from_sic(sic.get(cik_by_sym[s])) for s in syms}
    feats = gp.compute_features(ohlcv, sector_map)
    feats = feats.merge(uni, on=["symbol", "date"], how="inner")
    progress(f"ohlcv features: {len(feats):,} rows ({time.time() - t0:.0f}s)")

    snaps = pf.filing_snapshots(num, sub, ciks)
    progress(f"filing snapshots: {len(snaps):,} ({time.time() - t0:.0f}s)")
    ins = None
    if store.keys("form4"):
        f4 = store.read("form4")
        ins = pf.insider_events(f4[f4["issuer_cik"].isin(ciks)])
    br = None
    if store.keys("f13"):
        f13 = store.read("f13")
        names = pd.concat([sub[["cik", "name"]], tick_all[["cik", "name"]]]).drop_duplicates()
        br = pf.breadth_events(f13, pf.map_cusip_to_cik(f13, names))
        br = br[br["cik"].isin(ciks)]
    lang = store.read("lang") if store.keys("lang") else None
    grid = feats[["symbol", "date"]].copy()
    grid = grid.merge(px[["symbol", "date", "raw_close"]], on=["symbol", "date"], how="left")
    pit = pf.build_panel(px, grid[["symbol", "date"]], cik_by_sym, snaps, ins, br, lang)
    keep = ["symbol", "date", "cik", "mcap", "sector"] + pf.PIT_FEATURES
    panel = feats.merge(pit[keep], on=["symbol", "date"], how="inner")
    # rows whose 20-day forward window has not closed yet: what the shadow scorer scores
    last = panel["date"].max()
    live = panel[panel[gp.TARGET_COL].isna() & (panel["date"] > last - pd.Timedelta(days=45))].copy()
    panel, dropped = gp.p9.clean_panel(panel)
    ff = ff5_daily(store)
    if ff is not None:     # reported-only statistic: IC against FF5-residual forward returns
        from ml import gate_stats
        wide = px.pivot(index="date", columns="symbol", values="adj_close").sort_index()
        res = gate_stats.ff5_residual_forward(wide, ff, horizon=gp.HORIZON)
        panel = panel.merge(res, on=["date", "symbol"], how="left")
    fcols = [c for c in panel.columns if c not in ("symbol", "date", "cik", "sector", gp.TARGET_COL, "target_ff5")]
    panel[fcols] = panel[fcols].astype("float32")
    progress(f"panel: {len(panel):,} rows, {panel['symbol'].nunique()} names ({time.time() - t0:.0f}s)")

    cov = pf.coverage_report(uni, sub, cik_by_sym, {cik_by_sym[s] for s in prices["symbol"].unique()})
    feat_cov = {c: round(float(panel[c].notna().mean()), 3) for c in gp.BASE_FEATURES + gp.EXTENDED_FEATURES
                + pf.PIT_FEATURES if c in panel}
    meta = {"kind": "pit_panel", "built_at": time.strftime("%Y-%m-%dT%H:%M:%S"), "top_n": top_n,
            "universe_rule": "monthly top-N by 63d median dollar volume; price>=$3; >=252d history; "
                             "primary share class per CIK",
            "start": str(panel["date"].min().date()), "end": str(panel["date"].max().date()),
            "n_symbols": int(panel["symbol"].nunique()), "dropped_target_rows": dropped,
            "sample_symbols": sample_symbols, "seed": seed,
            "features": {"ohlcv": gp.BASE_FEATURES + gp.EXTENDED_FEATURES, "pit": pf.PIT_FEATURES},
            "feature_coverage": feat_cov, "coverage": cov,
            "sources": {k: v for k, v in _source_summary(store).items()},
            "decision_cutoff": "available_at <= 09:30 ET on the feature date",
            "finra_used": False}
    rec = save_panel(store, panel, meta, panel_id=panel_id)
    d = store.root / "panels" / rec["panel_id"]
    spy.to_parquet(d / "spy.parquet")
    if len(live):
        live[fcols] = live[fcols].astype("float32")
        live.to_parquet(d / "live.parquet", index=False)
    (d / "sectors.json").write_text(json.dumps({s: {"sector": v} for s, v in sector_map.items()}))
    if ff is not None:
        ff.to_parquet(d / "ff5_daily.parquet", index=False)
    progress(f"saved panel {rec['panel_id']} sha256 {rec['sha256'][:16]} ({time.time() - t0:.0f}s)")
    return rec


def _source_summary(store: PitStore) -> dict:
    from ml.pit_backfill import status
    return status(store)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Build a versioned PIT research panel")
    ap.add_argument("--root")
    ap.add_argument("--top-n", type=int, default=1000)
    ap.add_argument("--start", default="2011-01-01")
    ap.add_argument("--end")
    ap.add_argument("--sample-symbols", type=int, default=0)
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--panel-id", help="fixed id (default <date>-<sha256[:12]>)")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    rec = build(PitStore(a.root), top_n=a.top_n, start=a.start, end=a.end, sample_symbols=a.sample_symbols,
                seed=a.seed, panel_id=a.panel_id)
    print(json.dumps({k: rec[k] for k in ("panel_id", "sha256", "rows", "n_symbols", "start", "end")}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
