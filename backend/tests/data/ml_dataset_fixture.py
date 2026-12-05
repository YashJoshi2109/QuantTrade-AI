"""One invented world for the ML dataset tests. No network, no vendor data, invented values.

Ten securities, first half of 2024, all on the real stores (registry, raw price
store, corporate actions through the real reconciler, coverage, quality events,
history status). Knowledge date of the snapshots: 2024-07-02.

    DIVI   active. 2-for-1 split ex 04-15; cash dividend 0.50 ex 05-15, known 05-20 (pit_service_fixture)
    PLAIN  active, no actions
    HALT   active; zero volume on 05-21 (a halt: the bar exists and cannot fill an order)
    GAPP   active; NO bar on 05-21 (a blocking missing_session event)
    FAIL   last bar 05-24; delisted effective 05-28; holders could sell at 4.00 (final trading price)
    GONE   last bar 05-24; delisted effective 05-28; nothing says what holders received
    AMB1 / AMB2   two securities that both carry the same validated CUSIP
    UNRS   its only CUSIP mapping is unvalidated
    LATE   its validated CUSIP mapping became known on 05-22
    QEXC   active; an open blocking fingerprint_mismatch event over 05-06..05-08

CUSIPs use issuer numbers 990xxx (reserved for private use); CIKs are above any assigned one.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Dict, Iterable, List, Optional, Sequence

import numpy as np
import pandas as pd

import identifier_fakes as fk
import pit_service_fixture as svc
from data.providers.ohlcv.alpaca_adjusted_evidence import AdjustedCloseEvidence
from data.security_master.action_reconcile import ActionReconciler
from data.security_master.identifiers import IdentifierMapping, IdentifierType, ValidationStatus
from data.security_master.market_data import PointInTimeMarketData
from data.security_master.quality import QualityEventType, QualityStore
from data.security_master.raw_prices import RawBar, RawPriceStore
from data.security_master.registry import SecurityRegistry
from data.security_master.snapshot import SnapshotStore, UniverseDefinition
from data.security_master.status import HistoryStatus, StatusEvidence, StatusStore, TerminalReturnBasis
from data.security_master.trading_calendar import TradingCalendar
from ml import pit_features as pf
from ml.pit_dataset.config import DatasetConfig, LabelConfig, UniverseConfig

CAL = TradingCalendar()
SOURCE = svc.SOURCE
FIRST_DAY, LAST_DAY = svc.FIRST_DAY, svc.LAST_DAY
KNOWN_ON = svc.KNOWN_ON                      # 2024-07-01: the day coverage and reconciliation ran
KNOWLEDGE = date(2024, 7, 2)
MAPPING_KNOWN = date(2023, 12, 20)
LATE_KNOWN = date(2024, 5, 22)
HALT_DAY = GAP_DAY = date(2024, 5, 21)
LAST_BAR = date(2024, 5, 24)                 # FAIL and GONE stop trading
ENDED = date(2024, 5, 28)                    # first session after it (05-27 is Memorial Day)
FINAL_PRICE = 4.0
QEXC_START, QEXC_END = date(2024, 5, 6), date(2024, 5, 8)
GIT_COMMIT = "0123456789abcdef0123456789abcdef01234567"   # an invented commit id for the manifests

HORIZON = 5
SIGNAL_DATES = [date(2024, 5, 13), date(2024, 5, 17), date(2024, 5, 20), date(2024, 5, 22), date(2024, 5, 23),
                date(2024, 5, 24), date(2024, 5, 28), date(2024, 5, 29)]
CONFIG = DatasetConfig(universe=UniverseConfig(min_history_sessions=60), label=LabelConfig(horizon_sessions=HORIZON))

_CUSIP_BASE = {"DIVI": "99010110", "PLAIN": "99010210", "HALT": "99010310", "GAPP": "99010410",
               "FAIL": "99010510", "GONE": "99010610", "AMB": "99010710", "UNRS": "99010810",
               "LATE": "99010910", "QEXC": "99011010"}
CUSIP = {k: fk.cusip(v) for k, v in _CUSIP_BASE.items()}
CIK = {"DIVI": "9990001001", "PLAIN": "9990001002", "FAIL": "9990001005"}


def invented_bars(base: float, first: date, last: date, *, seed: int, skip: Iterable[date] = (),
                  zero_volume: Iterable[date] = ()) -> List[RawBar]:
    """Deterministic invented bars: a slow drift plus a small seeded wiggle, to the cent."""
    rng = np.random.default_rng(seed)
    skip, zero_volume = set(skip), set(zero_volume)
    out, close = [], base
    for d in CAL.sessions(first, last):
        step = float(rng.normal(0.0004, 0.012))
        close = round(max(1.0, close * (1.0 + step)), 2)
        volume = 0.0 if d in zero_volume else float(int(rng.integers(200_000, 900_000)))
        if d in skip:
            continue
        open_ = round(close * (1.0 - step / 2.0), 2)
        out.append(RawBar(d, open_, round(max(open_, close) * 1.004, 2), round(min(open_, close) * 0.996, 2),
                          close, volume))
    return out


def _mapping(name: str, id_type: IdentifierType, value: str, *, known: date = MAPPING_KNOWN,
             status: ValidationStatus = ValidationStatus.VALIDATED, valid_from: Optional[date] = FIRST_DAY
             ) -> IdentifierMapping:
    return IdentifierMapping(f"fixture:{name}", id_type, value, known, "fixture:listing", status,
                             valid_from if id_type is not IdentifierType.CIK else None, None)


@dataclass
class World:
    ids: Dict[str, str]                      # name -> security_id
    session: object

    def sid(self, name: str) -> str:
        return self.ids[name]

    def name(self, security_id: str) -> str:
        return next(n for n, s in self.ids.items() if s == security_id)

    def all_ids(self) -> List[str]:
        return sorted(self.ids.values())

    def closes(self, name: str) -> Dict[date, float]:
        return {b.bar_date: b.close for b in RawPriceStore(self.session).get_bars(self.ids[name], SOURCE)}


def _add_security(session, name: str, bars: Sequence[RawBar], *, mapping: Optional[IdentifierMapping]) -> str:
    """A security with stored raw bars, derived coverage, and its (empty) action
    history reconciled by the real reconciler against adjusted closes equal to the raw ones."""
    reg = SecurityRegistry(session)
    sid = reg.create_security(f"fixture:ml-dataset:{name}")
    if mapping is not None:
        reg.add_mapping(sid, mapping)
    RawPriceStore(session).append_bars(sid, SOURCE, bars, price_basis="raw", recorded_at=datetime(2024, 7, 1, 12))
    start, end = bars[0].bar_date, bars[-1].bar_date
    QualityStore(session).derive_raw_coverage(sid, SOURCE, start, end, known_at=KNOWN_ON,
                                              evidence={"ingest": "fixture", "state": "stored"})
    evidence = AdjustedCloseEvidence(name, "sip", start, end, end.isoformat(), True, 200, "fixture",
                                     closes={b.bar_date: b.close for b in bars})
    rec = ActionReconciler(session)
    rec.persist(rec.reconcile(sid, SOURCE, start, end, reported=[], adjusted=evidence), known_on=KNOWN_ON)
    return sid


def build_world(session) -> World:
    reg, status = SecurityRegistry(session), StatusStore(session)
    ids: Dict[str, str] = {}

    ids["DIVI"] = svc.build_world(session).security_id          # real provider + real reconciliation
    reg.add_mapping(ids["DIVI"], _mapping("DIVI", IdentifierType.CUSIP, CUSIP["DIVI"]))

    plain = {"PLAIN": 50.0, "QEXC": 30.0, "UNRS": 22.0, "LATE": 61.0}
    for i, (name, base) in enumerate(plain.items()):
        known = LATE_KNOWN if name == "LATE" else MAPPING_KNOWN
        vstatus = ValidationStatus.UNVALIDATED if name == "UNRS" else ValidationStatus.VALIDATED
        ids[name] = _add_security(session, name, invented_bars(base, FIRST_DAY, LAST_DAY, seed=10 + i),
                                  mapping=_mapping(name, IdentifierType.CUSIP, CUSIP[name], known=known,
                                                   status=vstatus))
    ids["HALT"] = _add_security(session, "HALT", invented_bars(40.0, FIRST_DAY, LAST_DAY, seed=21,
                                                               zero_volume=[HALT_DAY]),
                                mapping=_mapping("HALT", IdentifierType.CUSIP, CUSIP["HALT"]))
    ids["GAPP"] = _add_security(session, "GAPP", invented_bars(35.0, FIRST_DAY, LAST_DAY, seed=22, skip=[GAP_DAY]),
                                mapping=_mapping("GAPP", IdentifierType.CUSIP, CUSIP["GAPP"]))
    for name, base, seed in (("FAIL", 12.0, 31), ("GONE", 9.0, 32)):
        ids[name] = _add_security(session, name, invented_bars(base, FIRST_DAY, LAST_BAR, seed=seed),
                                  mapping=_mapping(name, IdentifierType.CUSIP, CUSIP[name]))
        status.record(ids[name], StatusEvidence(HistoryStatus.DELISTED, f"fixture:form-25:{name}",
                                                date(2024, 5, 29), effective_date=ENDED))
    status.record(ids["FAIL"], StatusEvidence(
        HistoryStatus.DELISTED, "fixture:otc-last-trade", date(2024, 6, 3), effective_date=ENDED,
        terminal_basis=TerminalReturnBasis.FINAL_TRADING_PRICE, terminal_value_per_share=FINAL_PRICE))
    # Two securities carrying one validated CUSIP: the registry's ingest would refuse this
    # (it never merges); it is forced here to stand for a mapping conflict in the store.
    for name, seed in (("AMB1", 41), ("AMB2", 42)):
        ids[name] = _add_security(session, name, invented_bars(70.0, FIRST_DAY, LAST_DAY, seed=seed),
                                  mapping=_mapping(name, IdentifierType.CUSIP, CUSIP["AMB"]))
    for name in ("DIVI", "PLAIN", "HALT", "QEXC", "LATE", "AMB1", "AMB2", "UNRS"):
        status.record(ids[name], StatusEvidence(HistoryStatus.ACTIVE, "fixture:bars", LAST_DAY))
    QualityStore(session).open_event(
        ids["QEXC"], SOURCE, QualityEventType.FINGERPRINT_MISMATCH, QEXC_START, QEXC_END, known_at=KNOWN_ON,
        reason="fixture: the stored bars do not match the vendor's fingerprint", evidence={"fixture": True})
    for name, cik in CIK.items():
        reg.add_mapping(ids[name], _mapping(name, IdentifierType.CIK, cik))
    session.flush()
    return World(ids, session)


def service(session, world: World, names: Optional[Sequence[str]] = None, *,
            knowledge: date = KNOWLEDGE) -> PointInTimeMarketData:
    """A point-in-time market data service over a snapshot of the named securities (default: all)."""
    ids = tuple(world.ids[n] for n in names) if names else tuple(world.all_ids())
    manifest = SnapshotStore(session).create(
        knowledge_date=knowledge, price_source=SOURCE,
        universe=UniverseDefinition("ml-dataset-fixture", ids, "invented securities of the ML dataset fixture"))
    return PointInTimeMarketData(session, manifest)


def make_session():
    """In-memory SQLite with the security-master, rename-lifecycle, pit_data and dataset-manifest tables."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.db.database import Base
    from app.models.pit_data import PIT_DATA_TABLES
    from app.models.security_lifecycle import SECURITY_LIFECYCLE_TABLES
    from app.models.security_master import SECURITY_MASTER_TABLES
    from ml.pit_dataset.models import ML_DATASET_TABLES

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine, tables=[
        m.__table__ for m in SECURITY_MASTER_TABLES + SECURITY_LIFECYCLE_TABLES + PIT_DATA_TABLES
        + ML_DATASET_TABLES])
    return sessionmaker(bind=engine)(), engine


# ---------------------------------------------------------------------------
# Invented SEC filings (the frames ml.pit_features reads)
# ---------------------------------------------------------------------------

def et(ts: str) -> pd.Timestamp:
    return pd.Timestamp(ts, tz="America/New_York").tz_convert("UTC")


LAST_FILING_ACCEPTED = et("2024-05-20 17:00")       # after the close of 05-20: first usable on 05-21


def filing_frames(cik: str, *, scale: float = 1.0, n_quarters: int = 12):
    """Quarterly 10-Q / 10-K filings whose last one was accepted on 2024-05-20 at 17:00 ET."""
    subs, nums = [], []
    last_period = pd.Timestamp("2024-03-31")
    for k in range(n_quarters):
        i = n_quarters - 1 - k                        # 0 = the latest filing
        period = last_period - pd.offsets.MonthEnd(3 * i)
        accepted = LAST_FILING_ACCEPTED - pd.Timedelta(days=91 * i)
        form = "10-K" if period.month == 12 else "10-Q"
        adsh = f"{cik}-{k:03d}"
        subs.append({"adsh": adsh, "cik": cik, "form": form, "period": period, "sic": 3571, "available_at": accepted})
        ly = period - pd.offsets.MonthEnd(12)

        def fact(tag, dd, qtrs, v, adsh=adsh, form=form, accepted=accepted):
            nums.append({"adsh": adsh, "tag": tag, "ddate": dd, "qtrs": qtrs, "uom": "USD", "value": v, "cik": cik,
                         "form": form, "available_at": accepted})
        q = 4 if form == "10-K" else 1
        eps = scale * (1.0 + 0.1 * k + 0.03 * ((k * 7) % 5))
        fact("EarningsPerShareDiluted", period, q, eps * q)
        fact("EarningsPerShareDiluted", ly, q, (eps - 0.35) * q)
        fact("NetIncomeLoss", period, q, scale * (50.0 + k) * q)
        fact("NetIncomeLoss", ly, q, scale * (46.0 + k) * q)
        fact("NetCashProvidedByUsedInOperatingActivities", period, q, scale * (60.0 + k) * q)
        fact("Assets", period, 0, scale * 1000.0 * 1.02 ** k)
        fact("StockholdersEquity", period, 0, scale * 400.0 * 1.02 ** k)
        fact("EntityCommonStockSharesOutstanding", period + pd.offsets.MonthEnd(1), 0, 100.0)
    return pd.DataFrame(subs), pd.DataFrame(nums)


def filing_snapshots(ciks: Dict[str, float]) -> pd.DataFrame:
    subs, nums = zip(*(filing_frames(cik, scale=scale) for cik, scale in ciks.items()))
    return pf.filing_snapshots(pd.concat(nums, ignore_index=True), pd.concat(subs, ignore_index=True))


# ---------------------------------------------------------------------------
# A second, separate world: one security with a dividend too small to confirm
# ---------------------------------------------------------------------------

SMALL_CUSIP = fk.cusip("99011110")


def build_small_dividend_world(session) -> str:
    """The NVDA shape of ``pit_service_fixture.small_dividend_world``: a verified split (ex 04-15)
    and a reported cash dividend of 0.0001 (ex 05-15, known 05-20) that the prices cannot
    confirm, persisted as ``reported_unconfirmable`` with its error bound. Returns its security ID."""
    world = svc.build_world(session, fake=svc.small_dividend_world())
    assert len(world.result.unconfirmed) == 1
    SecurityRegistry(session).add_mapping(world.security_id, _mapping("SMALL", IdentifierType.CUSIP, SMALL_CUSIP))
    StatusStore(session).record(world.security_id, StatusEvidence(HistoryStatus.ACTIVE, "fixture:bars", LAST_DAY))
    session.flush()
    return world.security_id
