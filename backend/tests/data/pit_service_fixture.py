"""One invented security for the coverage / reconciliation / snapshot / market-data tests.

DIVI: raw close rises one cent a calendar day from 100.00, 2-for-1 split ex
2024-04-15, cash dividend 0.50 ex 2024-05-15. Bars come from the fake Alpaca
transport through the real raw provider; the adjusted closes come through the
separate evidence path. No network, invented values.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date
from typing import List, Optional

from alpaca_fake import Company, FakeAlpaca, make_http, now_fn
from data.providers.alpaca_http import CORPORATE_ACTIONS_PATH
from data.providers.ohlcv.alpaca import AlpacaRawProvider
from data.providers.ohlcv.alpaca_adjusted_evidence import AdjustedCloseEvidence, AlpacaAdjustedEvidence
from data.security_master.action_reconcile import ActionReconciler, PersistReport, ReconciliationResult
from data.security_master.alpaca_actions import KnownAtPolicy, map_corporate_actions
from data.security_master.corporate_actions import ActionType, CorporateActionRecord
from data.security_master.quality import QualityStore
from data.security_master.raw_prices import RawPriceStore, bars_from_frame
from data.security_master.registry import SecurityRegistry

SYMBOL, SOURCE = "DIVI", "alpaca:sip:raw"
FIRST_DAY, LAST_DAY = date(2024, 1, 2), date(2024, 6, 28)
SPLIT_EX, DIVIDEND_EX, DIVIDEND_CASH = date(2024, 4, 15), date(2024, 5, 15), 0.50
DIVIDEND_KNOWN = date(2024, 5, 20)        # the dividend record reached us three sessions after its ex-date
KNOWN_ON = date(2024, 7, 1)               # the day the ingest and the reconciliation ran
SPLIT_ROW = {"id": "fixture-split", "symbol": SYMBOL, "ex_date": SPLIT_EX.isoformat(),
             "process_date": SPLIT_EX.isoformat(), "old_rate": 1, "new_rate": 2}
DIVIDEND_ROW = {"id": "fixture-dividend", "symbol": SYMBOL, "ex_date": DIVIDEND_EX.isoformat(),
                "rate": DIVIDEND_CASH, "currency": "USD"}


SMALL_DIVIDEND = 0.0001                   # on a price near 50.60: a twentieth of the rounding tolerance


def fake_world(*, report_split: bool = True, report_dividend: bool = True,
               dividend_rate: float = None, paid: float = DIVIDEND_CASH) -> FakeAlpaca:
    """``paid`` is the dividend inside the vendor's adjusted prices; ``dividend_rate`` is what its
    corporate-actions endpoint reports (default: the same)."""
    fake = FakeAlpaca([Company([(SYMBOL, None, None)], FIRST_DAY, date(2026, 12, 2), base=100.0,
                               splits=[(SPLIT_EX, 2.0)], dividends=[(DIVIDEND_EX, paid)])])
    if report_split:
        fake.actions["forward_splits"] = [dict(SPLIT_ROW)]
    if report_dividend:
        fake.actions["cash_dividends"] = [dict(DIVIDEND_ROW, rate=paid if dividend_rate is None else dividend_rate)]
    return fake


def small_dividend_world() -> FakeAlpaca:
    """The NVDA shape: a split, and a dividend far too small for the published prices to confirm."""
    return fake_world(paid=SMALL_DIVIDEND)


@dataclass
class World:
    fake: FakeAlpaca
    http: object
    security_id: str
    adjusted: AdjustedCloseEvidence
    reported: List[CorporateActionRecord]
    result: Optional[ReconciliationResult] = None
    persisted: Optional[PersistReport] = None


def fetch_reported(http, start: date, end: date, *, observed_on: date = KNOWN_ON) -> List[CorporateActionRecord]:
    paged = http.get_pages(CORPORATE_ACTIONS_PATH, {"symbols": SYMBOL, "start": start.isoformat(),
                                                    "end": end.isoformat(), "limit": 1000, "sort": "asc"}, max_pages=5)
    assert paged.complete
    mapped = map_corporate_actions(paged.pages, observed_on=observed_on,
                                   policy=KnownAtPolicy.EFFECTIVE_DATE_UPPER_BOUND)
    # The dividend record arrived late: it became known after its ex-date.
    return [replace(m.record, known_at=DIVIDEND_KNOWN) if m.record.action_type is ActionType.CASH_DIVIDEND
            else m.record for m in mapped.mapped]


def build_world(session, *, fake: Optional[FakeAlpaca] = None, start: date = FIRST_DAY, end: date = LAST_DAY,
                reconcile: bool = True, known_on: date = KNOWN_ON) -> World:
    """Ingest raw bars (real provider), derive coverage, and reconcile the reported actions."""
    fake = fake or fake_world()
    http = make_http(fake)
    provider = AlpacaRawProvider(http, feed="sip", now=now_fn)
    sid = SecurityRegistry(session).create_security("test:pit-service-fixture")
    fetch = provider.fetch_raw(SYMBOL, start.isoformat(), end.isoformat(), asof=end.isoformat())
    bars, _ = bars_from_frame(fetch.result.bars)
    RawPriceStore(session).append_bars(sid, fetch.source_id, bars, price_basis=fetch.result.price_basis,
                                       recorded_at=fetch.result.fetched_at)
    QualityStore(session).derive_raw_coverage(sid, SOURCE, start, end, known_at=known_on,
                                              evidence={"ingest": "fixture", "state": "stored"})
    adjusted = AlpacaAdjustedEvidence(http, feed="sip").fetch_adjusted_closes_for_reconciliation(
        SYMBOL, start, end, asof=end.isoformat())
    world = World(fake, http, sid, adjusted, fetch_reported(http, start, end))
    if reconcile:
        rec = ActionReconciler(session)
        world.result = rec.reconcile(sid, SOURCE, start, end, reported=world.reported, adjusted=adjusted)
        world.persisted = rec.persist(world.result, known_on=known_on)
    return world
