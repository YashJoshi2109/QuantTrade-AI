"""Bulk backfill commands. Run from ``backend/`` on the research worker, never on the production host.

    python -m data.backfill run [--stage S ...] [--max-units N] [--max-minutes M] [--reclaim-in-flight]
    python -m data.backfill status [--json]
    python -m data.backfill pause --reason "..."      a running job stops after its current batch
    python -m data.backfill resume
    python -m data.backfill retry-parked [--stage S] [--outcome O]
    python -m data.backfill reopen --stage S          redo a finished stage (its files are on another machine)

Needs RESEARCH_DATABASE_URL (data/research_db/config.py) and, for the stages
that call a vendor, ALPACA_API_KEY / ALPACA_SECRET_KEY, EDGAR_USER_AGENT and
optionally OPENFIGI_API_KEY. Settings: data/backfill/config.py. The delisting
evidence stages: data/backfill/delisting.py.
"""
from __future__ import annotations

import argparse
import json
import logging
import signal
import sys
from typing import List, Optional

from data.backfill.config import BackfillConfigError, load_config
from data.backfill.stages import STAGE_ORDER
from data.research_db.config import ResearchDatabaseConfigError
from data.research_db.guard import CrossDatabaseError


def sec_evidence_dir(free) -> str:
    """Raw cache of the delisting-evidence stages (fails-to-deliver files, EDGAR form indexes,
    Form 25 submissions, issuer filing lists and cover pages): next to the 13(f) lists, so
    ``RESEARCH_BACKFILL_DATA_DIR`` moves it too."""
    from pathlib import Path

    return str(Path(free.raw_sec_13f_lists).parent / "evidence")


def free_data_config(cfg):
    """The file locations of the job. ``RESEARCH_BACKFILL_DATA_DIR`` moves every worker-disk
    file the stages write (13(f) lists, OpenFIGI answers, raw SEC downloads) under one
    directory, so vendor files can be kept outside the checkout."""
    from data.config import FreeDataConfig

    if not cfg.data_dir:
        return FreeDataConfig()
    from pathlib import Path

    root = Path(cfg.data_dir).expanduser().resolve()
    return FreeDataConfig(
        raw_sec_13f_lists=str(root / "raw/sec/13f_lists"), raw_sec_ftd=str(root / "raw/sec/fails_to_deliver"),
        raw_sec_form_index=str(root / "raw/sec/form_index"), raw_openfigi=str(root / "raw/openfigi"),
        raw_ohlcv_alpaca=str(root / "raw/ohlcv/alpaca"), security_lists_dir=str(root / "processed/security_lists"),
        raw_sec_filings=str(root / "raw/sec/filings"))


def build_context(cfg, *, with_vendors: bool):
    """The pipeline objects of one job. Vendor clients are built once so their limiters are job-wide."""
    from data.backfill.stages import BackfillContext
    from data.ingestion.security_lists import SecurityListIngestion

    free = free_data_config(cfg)
    ctx = BackfillContext(cfg=cfg, lists=SecurityListIngestion(free))
    if cfg.delisting_evidence:
        from data.providers.identifiers.sec_download import SECDownloader

        # One downloader for every evidence stage: one request count, one raw cache; the
        # limiter and the 403/429 breaker (app.services.sec_http) are process-wide.
        ctx.sec = SECDownloader(free.sec_user_agent, sec_evidence_dir(free))
    if with_vendors:
        from data.providers.identifiers.sec_download import SECDownloader

        # sector_sic's downloader (its own raw cache; the limiter and the 403/429 breaker in
        # app.services.sec_http are process-wide, so it shares SEC's budget with ctx.sec).
        ctx.sec_downloader = SECDownloader(free.sec_user_agent, raw_dir=free.raw_sec_filings)
        from data.backfill.limits import ThrottledGet, alpaca_limiter
        from data.providers.alpaca_http import AlpacaCredentialsMissing, AlpacaMarketDataHttp
        from data.providers.ohlcv.alpaca import AlpacaRawProvider

        try:
            ctx.alpaca_http = AlpacaMarketDataHttp.from_app_settings(http_get=ThrottledGet(alpaca_limiter(cfg)))
            ctx.alpaca_provider = AlpacaRawProvider(ctx.alpaca_http, feed=cfg.feed, raw_dir=None, max_pages=60)
        except AlpacaCredentialsMissing as e:
            logging.getLogger(__name__).warning("Alpaca stages will fail: %s", e)
    return ctx


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(prog="python -m data.backfill", description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    a = sub.add_parser("run", help="run or resume the plan")
    a.add_argument("--stage", action="append", choices=STAGE_ORDER, help="only this stage (repeatable)")
    a.add_argument("--max-units", type=int)
    a.add_argument("--max-minutes", type=float)
    a.add_argument("--reclaim-in-flight", action="store_true",
                   help="re-open in-flight units at once (only when no other worker is running)")
    a.add_argument("--json", action="store_true")
    a = sub.add_parser("status", help="progress, estimates and parked units")
    a.add_argument("--json", action="store_true")
    a = sub.add_parser("pause", help="ask the running job to stop after its current batch")
    a.add_argument("--reason", default="")
    sub.add_parser("resume", help="clear the pause switch")
    a = sub.add_parser("retry-parked", help="give parked units a fresh set of attempts")
    a.add_argument("--stage", choices=STAGE_ORDER)
    a.add_argument("--outcome")
    a = sub.add_parser("reopen", help="make the finished units of one stage pending again")
    a.add_argument("--stage", choices=STAGE_ORDER, required=True)
    args = p.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")

    try:
        import os

        from data.backfill.plan import PlanStore
        from data.backfill.stages import build_stages
        from data.research_db.session import session_factory

        cfg = load_config()
        factory = session_factory()
        if args.cmd == "run":
            from data.backfill.job import BackfillJob

            job = BackfillJob(factory, cfg, build_stages(build_context(cfg, with_vendors=True)))
            signal.signal(signal.SIGINT, job.request_stop)
            signal.signal(signal.SIGTERM, job.request_stop)
            report = job.run(args.stage, max_units=args.max_units,
                             max_seconds=args.max_minutes * 60 if args.max_minutes else None,
                             reclaim_in_flight=args.reclaim_in_flight)
            print(json.dumps(report.to_dict(), indent=2) if args.json else
                  f"run ended: {report.stopped} {report.stop_detail}\n"
                  f"  units attempted {report.units_attempted}, vendor calls {report.calls}, "
                  f"rows written {report.rows_written}, crashed units re-opened {report.reclaimed}\n"
                  + "".join(f"  REFUSED {msg}\n" for msg in report.refused.values())
                  + "".join(f"  {s}: {o}\n" for s, o in report.outcomes.items()))
            return 0
        session = factory()
        try:
            plan = PlanStore(session, cfg.plan_id)
            if args.cmd == "status":
                from data.backfill.status import build_status, format_status

                status = build_status(plan, cfg, build_stages(build_context(cfg, with_vendors=False)),
                                      openfigi_key=bool(os.environ.get("OPENFIGI_API_KEY")))
                print(json.dumps(status, indent=2, default=str) if args.json else format_status(status))
            elif args.cmd == "pause":
                plan.pause(args.reason)
                print("paused: a running job stops after its current batch")
            elif args.cmd == "resume":
                plan.resume()
                print("pause cleared")
            elif args.cmd == "reopen":
                print(f"{plan.reopen(args.stage)} finished unit(s) of {args.stage} made pending")
            else:
                print(f"{plan.retry_parked(args.stage, args.outcome)} parked unit(s) made pending")
            return 0
        finally:
            session.close()
    except (ResearchDatabaseConfigError, CrossDatabaseError, BackfillConfigError) as e:
        print(f"REFUSED: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
