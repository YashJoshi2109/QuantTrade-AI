"""
Drive the three measured renames (FB->META, ANTM->ELV, SQ->XYZ) and the BBBY
ticker reuse through the real rename reconciliation workflow against the live
Alpaca API. See data/experiments/rename_verification.py.

What it does
  * Market-data GET requests only: daily bars with adjustment=raw through the
    raw provider. Nine requests when every fetch answers first time.
  * Scratch SQLite database (in memory unless --db is given) holding only the
    security-master and security-lifecycle tables. It never opens the
    application database.
  * Writes a Markdown table and a JSON file (requests, response shapes, every
    check result) to the git-ignored output directory. Keys and auth headers
    are never written.

Credentials: ALPACA_API_KEY / ALPACA_SECRET_KEY as resolved by the app's own
config loader (environment or backend/.env). Without them it exits with code 2
and requests nothing.

Needs the backend requirements installed, in particular httpx.

Run: cd backend && python scripts/alpaca_rename_verification.py [--feed sip|iex] [--out DIR] [--db FILE]
"""
import argparse
import json
import os
import sys
from datetime import datetime, timezone

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def scratch_session(path=None):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.db.database import Base
    from app.models.security_lifecycle import SECURITY_LIFECYCLE_TABLES
    from app.models.security_master import SECURITY_MASTER_TABLES

    engine = create_engine(f"sqlite:///{path}" if path else "sqlite://")
    Base.metadata.create_all(engine, tables=[m.__table__ for m in SECURITY_MASTER_TABLES + SECURITY_LIFECYCLE_TABLES])
    return sessionmaker(bind=engine)()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--feed", default="sip", choices=["sip", "iex"])
    parser.add_argument("--out", default=None,
                        help="output directory (default: data/raw/alpaca_experiments, git-ignored)")
    parser.add_argument("--db", default=None, help="scratch SQLite file (default: in memory)")
    args = parser.parse_args(argv)

    from data.config import BASE_DIR
    from data.experiments.rename_verification import run_rename_verification, summary, to_markdown
    from data.providers.alpaca_http import AlpacaCredentialsMissing, AlpacaMarketDataHttp
    from data.providers.ohlcv.alpaca import AlpacaRawProvider

    try:
        http = AlpacaMarketDataHttp.from_app_settings()
    except AlpacaCredentialsMissing as e:
        print(f"Not run: {e}. Nothing was requested.")
        return 2

    session = scratch_session(args.db)
    try:
        rows = run_rename_verification(session, AlpacaRawProvider(http, feed=args.feed))
        session.commit()
    finally:
        session.close()

    out_dir = args.out or str(BASE_DIR / "data/raw/alpaca_experiments")
    os.makedirs(out_dir, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    table = to_markdown(rows)
    with open(os.path.join(out_dir, f"rename_verification_{args.feed}_{stamp}.md"), "w") as f:
        f.write(table + "\n")
    with open(os.path.join(out_dir, f"rename_verification_{args.feed}_{stamp}.json"), "w") as f:
        json.dump(dict(summary(rows), run_at=stamp, feed=args.feed, http_requests=http.requests_sent), f,
                  indent=2, default=str)
    print(table)
    print(f"\n{http.requests_sent} requests. Results in {out_dir}")
    return 0 if all(r.verdict == "pass" for r in rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
