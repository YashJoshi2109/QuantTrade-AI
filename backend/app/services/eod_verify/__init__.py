"""Nightly end-of-day verification of daily bars and portfolio P&L.

After every NYSE trading day (holiday- and early-close-aware), at 22:15 UTC:

  bars        session bar present for every held + screener-universe ticker
              (missing ones fetched), close vs Alpaca SIP within 0.5%, gaps in
              the last 10 sessions, split breaks, retired/delisted held tickers
              (app.services.eod_verify.bars)
  portfolios  ledger replay vs stored realized P&L per sell, positions, cash and
              the session snapshot (0.01 USD / 1 bp); unpriced holdings are
              flagged, never valued at cost (app.services.eod_verify.portfolios)

Results: eod_verification_runs / eod_verification_issues, the ``data_integrity``
status probe and GET /api/v1/admin/data/verification.
"""
from app.services.eod_verify.common import session_to_verify  # noqa: F401
from app.services.eod_verify.runner import (admin_view, latest_finished_run, run_verification,  # noqa: F401
                                            run_verification_sync, stale_after)
