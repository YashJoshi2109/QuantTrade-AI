"""
Live check of the Alpaca asset reference endpoint for a few symbols: does it
tell an active symbol, a delisted one (inactive record) and a fictional one
(404) apart, and what asset id does it give. See
data/providers/identifiers/alpaca_assets.py.

What it does
  * GET /v2/assets/{symbol} only, one request per symbol, through the offline
    pipeline's allow-listed HTTP layer. No trading, order, position or account
    endpoint is reachable from it.
  * Opens no database and attaches nothing: it prints one line per symbol and
    writes a JSON file to the git-ignored output directory. Keys and auth
    headers are never written.

Credentials: ALPACA_API_KEY / ALPACA_SECRET_KEY as resolved by the app's own
config loader (environment or backend/.env). Without them it exits with code 2
and requests nothing.

Needs the backend requirements installed, in particular httpx.

Run: cd backend && python scripts/alpaca_asset_check.py AAPL BBBY ZZZZQQ [--live-host] [--out DIR]
"""
import argparse
import json
import os
import sys
from dataclasses import asdict
from datetime import datetime, timezone

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

MAX_SYMBOLS = 25


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("symbols", nargs="+", help=f"up to {MAX_SYMBOLS} symbols")
    parser.add_argument("--live-host", action="store_true",
                        help="read from api.alpaca.markets instead of paper-api.alpaca.markets (same GET)")
    parser.add_argument("--out", default=None,
                        help="output directory (default: data/raw/alpaca_experiments, git-ignored)")
    args = parser.parse_args(argv)
    if len(args.symbols) > MAX_SYMBOLS:
        print(f"Not run: {len(args.symbols)} symbols given, at most {MAX_SYMBOLS} per run.")
        return 2

    from data.config import BASE_DIR
    from data.providers.alpaca_http import AlpacaCredentialsMissing, AlpacaMarketDataHttp
    from data.providers.identifiers.alpaca_assets import AlpacaAssetProvider

    try:
        http = AlpacaMarketDataHttp.from_app_settings()
    except AlpacaCredentialsMissing as e:
        print(f"Not run: {e}. Nothing was requested.")
        return 2

    host = "https://api.alpaca.markets" if args.live_host else "https://paper-api.alpaca.markets"
    provider = AlpacaAssetProvider(http, base_url=host)
    rows = []
    for symbol in args.symbols:
        obs = provider.fetch(symbol)
        rows.append(asdict(obs))
        print(f"{obs.symbol:<10} {obs.outcome:<10} http={obs.http_status} status={obs.status or '-':<9} "
              f"exchange={obs.exchange or '-':<8} tradable={obs.tradable} id={obs.asset_id or '-'} {obs.detail}")

    out_dir = args.out or str(BASE_DIR / "data/raw/alpaca_experiments")
    os.makedirs(out_dir, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    path = os.path.join(out_dir, f"asset_check_{stamp}.json")
    with open(path, "w") as f:
        json.dump({"run_at": stamp, "host": host, "http_requests": http.requests_sent, "assets": rows}, f,
                  indent=2, default=str)
    print(f"{http.requests_sent} GET requests; wrote {path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
