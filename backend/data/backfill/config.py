"""Backfill settings. Environment (``RESEARCH_BACKFILL_*``), with defaults.

Scope
    RESEARCH_BACKFILL_PLAN_ID                 default   name of the work plan
    RESEARCH_BACKFILL_START_DATE              2016-01-04  first bar date
    RESEARCH_BACKFILL_END_DATE                (unset)   last bar date. Unset: yesterday on the first
                                                        run, then pinned in the plan so a later run
                                                        does not refetch. Set a later date to extend.
    RESEARCH_BACKFILL_FEED                    sip       Alpaca feed (sip | iex | otc)
    RESEARCH_BACKFILL_SEC_FIRST_QUARTER       2015q3    first 13(f) list to ingest
    RESEARCH_BACKFILL_SEC_LAST_QUARTER        (unset)   last 13(f) list. Unset: the last quarter that
                                                        ended 45 days ago, pinned in the plan on the
                                                        first run. Set a later quarter to extend.
    RESEARCH_BACKFILL_ONLY_CUSIPS             (unset)   restrict the plan to these CUSIPs: a comma- or
                                                        space-separated list, or @path to a file with
                                                        one per line. For a pilot or a dress rehearsal
                                                        on a handful of securities. Unset: every
                                                        mappable CUSIP of the stored 13(f) lists.

Worker disk
    RESEARCH_BACKFILL_DATA_DIR                (unset)   directory for the files the job keeps on the
                                                        worker (13(f) lists, OpenFIGI answers, raw SEC
                                                        downloads). Unset: backend/data/raw and
                                                        backend/data/processed inside the checkout
                                                        (git-ignored). Set it to keep vendor files
                                                        outside the repository.

Vendor limits (global to the job, see data/backfill/limits.py)
    RESEARCH_BACKFILL_ALPACA_CALLS_PER_MINUTE 200       the plan's documented limit (Basic: 200)
    RESEARCH_BACKFILL_ALPACA_SAFETY           0.9       fraction of the limit the job uses (180/min)
    RESEARCH_BACKFILL_ALPACA_SYMBOLS_PER_REQUEST 20     symbols in one bars request (1 = no batching)
    OpenFIGI: 25 requests/min without OPENFIGI_API_KEY, 250 with it, at 80% (the provider's own limiter).
    SEC: app.services.sec_http, 7 requests/s process-wide and a circuit breaker on 403/429.

Retry bounds
    RESEARCH_BACKFILL_MAX_ATTEMPTS            5         failed attempts (error, rate limit) before parking
    RESEARCH_BACKFILL_MAX_EMPTY_ATTEMPTS      3         empty answers (empty_200) before parking
    RESEARCH_BACKFILL_EMPTY_RETRY_HOURS       24        wait before asking again after an empty answer
    RESEARCH_BACKFILL_BLOCKED_RECHECK_HOURS   24        wait before re-checking a rename-blocked unit
    RESEARCH_BACKFILL_RETRY_BASE_MINUTES      5         first backoff; doubles, capped at 6 hours
    RESEARCH_BACKFILL_LEASE_SECONDS           900       an in-flight unit older than this is taken as crashed

Protecting the shared instance
    RESEARCH_BACKFILL_INSERT_ROWS             1000      rows per INSERT statement
    RESEARCH_BACKFILL_WRITE_PAUSE_MS          200       sleep after every commit that wrote rows
    RESEARCH_BACKFILL_PAUSE_FILE              (unset)   if this file exists the job stops between units

Batch sizes
    RESEARCH_BACKFILL_OPENFIGI_CUSIPS_PER_UNIT   100
    RESEARCH_BACKFILL_REGISTRY_CUSIPS_PER_UNIT   200
    RESEARCH_BACKFILL_ACTIONS_POLICY          observed  observed | effective_date_upper_bound

Point-in-time sector (SIC from EDGAR filing headers, stage sector_sic)
    RESEARCH_BACKFILL_SECTOR_FORMS            10-K,10-K405,10-KSB,10-KT,10-Q,10-QSB,10-QT,20-F,40-F
                                                        forms whose headers are read (amendments included)
    RESEARCH_BACKFILL_SECTOR_LOOKBACK_DAYS    400       headers are read from this many days before the
                                                        start date, so the sector is known on the first day
Delisting evidence (data/backfill/delisting.py)
    RESEARCH_BACKFILL_DELISTING_EVIDENCE      1         0 leaves out the stages ftd_tickers, form25_index,
                                                        delisting_evidence and terminal_values (and the
                                                        two CIK-link stages, which need ftd_tickers)
    RESEARCH_BACKFILL_COVER_FILINGS_PER_NOTICE 3        filings whose cover page is read, at most, to link
                                                        the issuer of a Form 25 to a security (2 SEC
                                                        requests each, plus one for the issuer's filing list)
CIK links of live securities (data/backfill/cik_links.py, stages cik_candidates and cik_cover_links)
    RESEARCH_BACKFILL_COVER_LINKS             1         0 leaves the two stages out (sector_sic then sees only
                                                        the links delisting_evidence records)
    RESEARCH_BACKFILL_COVER_LINK_SPACING_DAYS 365       at most this many days between two strong cover-page
                                                        links of an issuer (1..400; a link serves 400 days)
    RESEARCH_BACKFILL_COVER_LINK_MAX_READS    24        cover pages read per issuer, at most
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Mapping, Optional, Tuple

# The same default as the provider (kept literal here so the config imports nothing heavy).
DEFAULT_SECTOR_FORMS: Tuple[str, ...] = ("10-K", "10-K405", "10-KSB", "10-KT", "10-Q", "10-QSB", "10-QT",
                                         "20-F", "40-F")

PREFIX = "RESEARCH_BACKFILL_"
DEFAULT_START = date(2016, 1, 4)


class BackfillConfigError(ValueError):
    pass


@dataclass(frozen=True)
class BackfillConfig:
    plan_id: str = "default"
    start_date: date = DEFAULT_START
    end_date: Optional[date] = None
    feed: str = "sip"
    sec_first_quarter: str = "2015q3"
    sec_last_quarter: str = ""
    alpaca_calls_per_minute: int = 200
    alpaca_safety: float = 0.9
    alpaca_symbols_per_request: int = 20
    max_attempts: int = 5
    max_empty_attempts: int = 3
    empty_retry_hours: float = 24.0
    blocked_recheck_hours: float = 24.0
    retry_base_minutes: float = 5.0
    lease_seconds: int = 900
    insert_rows: int = 1000
    write_pause_ms: int = 200
    pause_file: str = ""
    openfigi_cusips_per_unit: int = 100
    registry_cusips_per_unit: int = 200
    actions_policy: str = "observed"
    sector_forms: Tuple[str, ...] = DEFAULT_SECTOR_FORMS
    sector_lookback_days: int = 400
    only_cusips: Tuple[str, ...] = ()
    data_dir: str = ""
    delisting_evidence: bool = True
    cover_filings_per_notice: int = 3
    cover_links: bool = True
    cover_link_spacing_days: int = 365
    cover_link_max_reads: int = 24

    def __post_init__(self) -> None:
        if not 0.1 <= self.alpaca_safety <= 1.0:
            raise BackfillConfigError("alpaca safety margin must be between 0.1 and 1.0")
        if self.alpaca_calls_per_minute < 1 or not 1 <= self.alpaca_symbols_per_request <= 100:
            raise BackfillConfigError("alpaca calls per minute must be >= 1 and symbols per request 1..100")
        if self.max_attempts < 1 or self.max_empty_attempts < 1:
            raise BackfillConfigError("attempt bounds must be at least 1")
        if self.end_date is not None and self.end_date < self.start_date:
            raise BackfillConfigError("end date is before start date")
        if self.actions_policy not in ("observed", "effective_date_upper_bound"):
            raise BackfillConfigError("actions policy must be observed or effective_date_upper_bound")
        if self.insert_rows < 1 or self.lease_seconds < 1:
            raise BackfillConfigError("insert rows and lease seconds must be positive")
        if not self.sector_forms or self.sector_lookback_days < 0:
            raise BackfillConfigError("sector forms must not be empty and the sector look-back cannot be negative")
        if not 0 <= self.cover_filings_per_notice <= 10:
            raise BackfillConfigError("cover filings per notice must be between 0 and 10")
        if not 1 <= self.cover_link_spacing_days <= 400:
            raise BackfillConfigError("cover link spacing must be between 1 and 400 days (a link serves 400 days)")
        if not 0 <= self.cover_link_max_reads <= 200:
            raise BackfillConfigError("cover link max reads must be between 0 and 200")

    @property
    def alpaca_effective_calls_per_minute(self) -> int:
        return max(1, int(self.alpaca_calls_per_minute * self.alpaca_safety))

    def to_dict(self) -> dict:
        d = dict(self.__dict__)
        d["start_date"] = self.start_date.isoformat()
        d["end_date"] = self.end_date.isoformat() if self.end_date else None
        d["only_cusips"] = list(self.only_cusips)
        d["alpaca_effective_calls_per_minute"] = self.alpaca_effective_calls_per_minute
        d["sector_forms"] = list(self.sector_forms)
        return d


def load_config(env: Optional[Mapping[str, str]] = None) -> BackfillConfig:
    env = os.environ if env is None else env
    defaults = BackfillConfig()

    def raw(name: str) -> str:
        return (env.get(PREFIX + name) or "").strip()

    def num(name: str, default, cast):
        value = raw(name)
        if not value:
            return default
        try:
            return cast(value)
        except ValueError:
            raise BackfillConfigError(f"{PREFIX}{name} is not a valid number") from None

    def day(name: str, default):
        value = raw(name)
        if not value:
            return default
        try:
            return date.fromisoformat(value)
        except ValueError:
            raise BackfillConfigError(f"{PREFIX}{name} must be YYYY-MM-DD") from None

    def flag(name: str, default: bool) -> bool:
        value = raw(name).lower()
        if not value:
            return default
        if value in ("1", "true", "yes", "on"):
            return True
        if value in ("0", "false", "no", "off"):
            return False
        raise BackfillConfigError(f"{PREFIX}{name} must be 1 or 0")

    def cusips(name: str) -> Tuple[str, ...]:
        value = raw(name)
        if value.startswith("@"):
            try:
                value = Path(value[1:]).expanduser().read_text()
            except OSError as e:
                raise BackfillConfigError(f"{PREFIX}{name}: cannot read {value[1:]}: {e.strerror}") from None
        lines = [line.split("#", 1)[0] for line in value.splitlines()] or [value]
        items = [c.strip().upper() for line in lines for c in line.replace(",", " ").split()]
        bad = [c for c in items if len(c) != 9 or not c.isalnum()]
        if bad:
            raise BackfillConfigError(f"{PREFIX}{name}: not 9-character CUSIPs: {', '.join(bad[:5])}")
        return tuple(sorted(set(items)))

    return BackfillConfig(
        plan_id=raw("PLAN_ID") or defaults.plan_id,
        start_date=day("START_DATE", defaults.start_date),
        end_date=day("END_DATE", None),
        feed=raw("FEED") or defaults.feed,
        sec_first_quarter=raw("SEC_FIRST_QUARTER") or defaults.sec_first_quarter,
        sec_last_quarter=raw("SEC_LAST_QUARTER"),
        alpaca_calls_per_minute=num("ALPACA_CALLS_PER_MINUTE", defaults.alpaca_calls_per_minute, int),
        alpaca_safety=num("ALPACA_SAFETY", defaults.alpaca_safety, float),
        alpaca_symbols_per_request=num("ALPACA_SYMBOLS_PER_REQUEST", defaults.alpaca_symbols_per_request, int),
        max_attempts=num("MAX_ATTEMPTS", defaults.max_attempts, int),
        max_empty_attempts=num("MAX_EMPTY_ATTEMPTS", defaults.max_empty_attempts, int),
        empty_retry_hours=num("EMPTY_RETRY_HOURS", defaults.empty_retry_hours, float),
        blocked_recheck_hours=num("BLOCKED_RECHECK_HOURS", defaults.blocked_recheck_hours, float),
        retry_base_minutes=num("RETRY_BASE_MINUTES", defaults.retry_base_minutes, float),
        lease_seconds=num("LEASE_SECONDS", defaults.lease_seconds, int),
        insert_rows=num("INSERT_ROWS", defaults.insert_rows, int),
        write_pause_ms=num("WRITE_PAUSE_MS", defaults.write_pause_ms, int),
        pause_file=raw("PAUSE_FILE"),
        openfigi_cusips_per_unit=num("OPENFIGI_CUSIPS_PER_UNIT", defaults.openfigi_cusips_per_unit, int),
        registry_cusips_per_unit=num("REGISTRY_CUSIPS_PER_UNIT", defaults.registry_cusips_per_unit, int),
        actions_policy=raw("ACTIONS_POLICY") or defaults.actions_policy,
        sector_forms=tuple(f.strip().upper() for f in raw("SECTOR_FORMS").split(",") if f.strip())
        or defaults.sector_forms,
        sector_lookback_days=num("SECTOR_LOOKBACK_DAYS", defaults.sector_lookback_days, int),
        only_cusips=cusips("ONLY_CUSIPS"),
        data_dir=raw("DATA_DIR"),
        delisting_evidence=flag("DELISTING_EVIDENCE", defaults.delisting_evidence),
        cover_filings_per_notice=num("COVER_FILINGS_PER_NOTICE", defaults.cover_filings_per_notice, int),
        cover_links=flag("COVER_LINKS", defaults.cover_links),
        cover_link_spacing_days=num("COVER_LINK_SPACING_DAYS", defaults.cover_link_spacing_days, int),
        cover_link_max_reads=num("COVER_LINK_MAX_READS", defaults.cover_link_max_reads, int),
    )
