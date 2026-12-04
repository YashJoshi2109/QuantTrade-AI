"""
Reconcile Alpaca's reported corporate actions against the actions its own prices
imply, for a few symbols, against the live API. See
data/security_master/action_reconcile.py for the rules.

What it does
  * Market-data GET requests only: daily bars with adjustment=raw (through the
    raw provider), daily bars with adjustment=all (through the separate evidence
    path; closes only, never stored as prices), and corporate actions. No order,
    account or funding call. Three requests per symbol plus paging.
  * Everything runs against a scratch SQLite database (in memory unless --db is
    given). It never opens the application database. Each symbol gets a scratch
    security ID; nothing here resolves or creates a real one.
  * History has no announcement date at the vendor, so reported actions are
    mapped with known_at = the effective date (the documented upper bound).
  * Prints one line per symbol (verified, reported-unconfirmable, unresolved)
    and writes the full result (verified facts, reported-unconfirmable small
    actions with their error bound, unresolved intervals with evidence) as JSON under data/raw/ (git-ignored:
    the evidence contains vendor prices and must not be committed).

Credentials: ALPACA_API_KEY / ALPACA_SECRET_KEY as resolved by the app's own
config loader (environment or backend/.env). Without them it exits with code 2
and requests nothing.

Run: cd backend && python scripts/alpaca_action_reconciliation.py --symbols MSFT,AAPL \
         --start 2024-01-02 --end 2024-12-31 [--feed sip] [--out DIR] [--db FILE]
"""
import argparse
import json
import os
import sys
from datetime import date, datetime, timezone

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

MAX_SYMBOLS = 10


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--symbols", required=True, help=f"comma-separated, at most {MAX_SYMBOLS}")
    parser.add_argument("--start", required=True)
    parser.add_argument("--end", required=True)
    parser.add_argument("--feed", default="sip", choices=["sip", "iex"])
    parser.add_argument("--out", default=None,
                        help="output directory (default: data/raw/action_reconciliation, git-ignored)")
    parser.add_argument("--db", default=None, help="scratch SQLite file (default: in memory)")
    args = parser.parse_args(argv)
    symbols = sorted({s.strip().upper() for s in args.symbols.split(",") if s.strip()})
    if not symbols or len(symbols) > MAX_SYMBOLS:
        parser.error(f"between 1 and {MAX_SYMBOLS} symbols")
    start, end = date.fromisoformat(args.start), date.fromisoformat(args.end)

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.db.database import Base
    from app.models.pit_data import PIT_DATA_TABLES
    from app.models.security_master import SECURITY_MASTER_TABLES
    from data.config import BASE_DIR
    from data.providers.alpaca_http import (CORPORATE_ACTIONS_PATH, AlpacaCredentialsMissing,
                                            AlpacaMarketDataHttp)
    from data.providers.ohlcv.alpaca import AlpacaRawProvider
    from data.providers.ohlcv.alpaca_adjusted_evidence import AlpacaAdjustedEvidence
    from data.security_master.action_reconcile import ActionReconciler
    from data.security_master.alpaca_actions import KnownAtPolicy, map_corporate_actions
    from data.security_master.quality import QualityStore
    from data.security_master.raw_prices import RawPriceStore, bars_from_frame
    from data.security_master.registry import SecurityRegistry

    try:
        http = AlpacaMarketDataHttp.from_app_settings()
    except AlpacaCredentialsMissing as e:
        print(f"Not run: {e}. Nothing was requested.")
        return 2

    engine = create_engine(f"sqlite:///{args.db}" if args.db else "sqlite://")
    Base.metadata.create_all(engine, tables=[m.__table__ for m in SECURITY_MASTER_TABLES + PIT_DATA_TABLES])
    session = sessionmaker(bind=engine)()
    today = datetime.now(timezone.utc).date()
    provider = AlpacaRawProvider(http, feed=args.feed)
    evidence_path = AlpacaAdjustedEvidence(http, feed=args.feed)
    reconciler = ActionReconciler(session)
    out_rows = []
    try:
        for sym in symbols:
            sid = SecurityRegistry(session).create_security("script:action-reconciliation-scratch", f"symbol={sym}")
            asof = end.isoformat()
            fetch = provider.fetch_raw(sym, start.isoformat(), end.isoformat(), asof=asof, use_cache=False)
            if not fetch.result.has_data:
                print(f"{sym}: raw bars {fetch.result.status.value}: {fetch.result.detail}")
                out_rows.append({"symbol": sym, "raw": fetch.summary()})
                continue
            bars, _ = bars_from_frame(fetch.result.bars)
            RawPriceStore(session).append_bars(sid, fetch.source_id, bars, price_basis=fetch.result.price_basis,
                                               recorded_at=fetch.result.fetched_at)
            QualityStore(session).derive_raw_coverage(sid, fetch.source_id, bars[0].bar_date, bars[-1].bar_date,
                                                      known_at=today, evidence={"script": "action_reconciliation"})
            adjusted = evidence_path.fetch_adjusted_closes_for_reconciliation(sym, start, end, asof=asof)
            paged = http.get_pages(CORPORATE_ACTIONS_PATH, {"symbols": sym, "start": args.start, "end": args.end,
                                                           "limit": 1000, "sort": "asc"}, max_pages=10)
            if not paged.complete:
                print(f"{sym}: corporate actions HTTP {paged.last.status}: incomplete; not reconciled")
                out_rows.append({"symbol": sym, "actions_http_status": paged.last.status})
                continue
            mapped = map_corporate_actions(paged.pages, observed_on=today,
                                           policy=KnownAtPolicy.EFFECTIVE_DATE_UPPER_BOUND)
            reported = [m.record for m in mapped.mapped if m.symbol == sym]
            result = reconciler.reconcile(sid, fetch.source_id, start, end, reported=reported, adjusted=adjusted)
            persisted = reconciler.persist(result, known_on=today)
            s = result.summary()
            print(f"{sym}: {s['intervals_examined']} intervals, reported {len(reported)}, verified "
                  f"{s['verified']}, reported-unconfirmable {s['reported_unconfirmable']} (summed error bound "
                  f"{s['unconfirmed_error_bound']:.2e}), unresolved {s['unresolved'] or 'none'}, blocking "
                  f"exclusions opened {len(persisted.events_opened)}")
            out_rows.append({
                "symbol": sym, "summary": s, "mapping_skipped": mapped.skipped,
                "verified": [{"action_key": f.record.action_key, "type": f.record.action_type.value,
                              "effective_date": f.record.effective_date, "ratio": f.record.ratio,
                              "cash_amount": f.record.cash_amount, "step_date": f.step_date,
                              "observed_factor": f.observed_factor, "expected_factor": f.expected_factor,
                              "method": f.method} for f in result.verified],
                "reported_unconfirmable": [
                    {"action_key": f.record.action_key, "type": f.record.action_type.value,
                     "effective_date": f.record.effective_date, "cash_amount": f.record.cash_amount,
                     "step_date": f.step_date, "observed_factor": f.observed_factor, "tolerance": f.tolerance,
                     "reported_effect": f.reported_effect, "return_error_bound": f.return_error_bound,
                     "policy_version": f.policy_version} for f in result.unconfirmed],
                "unresolved": [{"kind": u.kind.value, "start": u.start, "end": u.end, "reason": u.reason,
                                "evidence": u.evidence} for u in result.unresolved],
                "not_checked": [{"action_key": a.action_key, "why": why} for a, why in result.not_checked],
            })
        session.commit()
    finally:
        session.close()

    out_dir = args.out or str(BASE_DIR / "data/raw/action_reconciliation")
    os.makedirs(out_dir, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = os.path.join(out_dir, f"reconciliation_{args.feed}_{stamp}.json")
    with open(path, "w") as f:
        json.dump({"run_at": stamp, "feed": args.feed, "start": args.start, "end": args.end,
                   "http_requests": http.requests_sent, "rows": out_rows}, f, indent=2, default=str)
    print(f"\n{http.requests_sent} requests. Results in {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
