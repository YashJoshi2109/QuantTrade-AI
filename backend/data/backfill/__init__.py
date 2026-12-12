"""Resumable bulk backfill for the offline research worker.

    SEC 13(f) lists -> OpenFIGI mapping -> registry ingest -> delisting evidence (fails-to-deliver
    tickers, Form 25) -> Alpaca raw bars -> corporate actions -> reconciliation -> terminal values

A persisted work plan in the research database (``data.backfill.models``),
rate limits that are global to the job (``data.backfill.limits``), one stage
per source (``data.backfill.stages``, ``data.backfill.delisting``) and the runner (``data.backfill.job``).

    python -m data.backfill run        run (or resume) the plan
    python -m data.backfill status     progress, estimates, parked units
    python -m data.backfill pause      ask a running job to stop after the current unit

Offline only. The web application imports none of this and schedules none of
it. Importing this package imports nothing else.
"""
