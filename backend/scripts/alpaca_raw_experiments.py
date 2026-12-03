"""
Run the Alpaca raw-bar experiment matrix against the live API (the gate for a
full historical backfill). See data/experiments/alpaca_matrix.py.

What it does
  * Market-data GET requests only: daily bars (adjustment=raw through the raw
    provider; adjustment=all only for the split/dividend comparison), corporate
    actions, and the read-only asset record. No order, account or funding call.
  * About 110 requests, inside one minute of the Basic plan's 200/min quota.
  * Every row runs through AlpacaRawProvider -> FetchResult -> RawPriceStore ->
    fingerprint / registry against a scratch SQLite database (in memory unless
    --db is given). It never opens the application database.
  * Writes a Markdown table and a JSON file with every request's parameters,
    HTTP status and response shape. Keys and auth headers are never written.

Credentials: ALPACA_API_KEY / ALPACA_SECRET_KEY as resolved by the app's own
config loader (environment or backend/.env). Without them it exits with code 2
and requests nothing.

Needs the backend requirements installed, in particular httpx (the transport the
shared Alpaca REST core uses); a bare interpreter fails on the first request.

Run: cd backend && python scripts/alpaca_raw_experiments.py [--feed sip|iex] [--out DIR] [--db FILE]
"""
import argparse
import json
import os
import sys
from datetime import datetime, timezone

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--feed", default="sip", choices=["sip", "iex"])
    parser.add_argument("--out", default=None,
                        help="output directory (default: data/raw/alpaca_experiments, git-ignored)")
    parser.add_argument("--db", default=None, help="scratch SQLite file (default: in memory)")
    args = parser.parse_args(argv)

    from data.config import BASE_DIR
    from data.experiments.alpaca_matrix import AlpacaExperimentMatrix, scratch_session, to_markdown
    from data.providers.alpaca_http import AlpacaCredentialsMissing, AlpacaMarketDataHttp

    try:
        http = AlpacaMarketDataHttp.from_app_settings()
    except AlpacaCredentialsMissing as e:
        print(f"Not run: {e}. Nothing was requested.")
        return 2

    session = scratch_session(args.db)
    try:
        rows = AlpacaExperimentMatrix(http, session, feed=args.feed).run_all()
        session.commit()
    finally:
        session.close()

    out_dir = args.out or str(BASE_DIR / "data/raw/alpaca_experiments")
    os.makedirs(out_dir, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    table = to_markdown(rows)
    with open(os.path.join(out_dir, f"matrix_{args.feed}_{stamp}.md"), "w") as f:
        f.write(table + "\n")
    with open(os.path.join(out_dir, f"matrix_{args.feed}_{stamp}.json"), "w") as f:
        json.dump({"run_at": stamp, "feed": args.feed, "http_requests": http.requests_sent,
                   "rows": [r.to_dict() for r in rows]}, f, indent=2, default=str)
    print(table)
    print(f"\n{http.requests_sent} requests. Results in {out_dir}")
    return 0 if all(r.verdict == "pass" for r in rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
