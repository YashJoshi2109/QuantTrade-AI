"""``RawPriceStore.append_bars_bulk`` stores exactly what ``append_bars`` (the reference) stores.

A randomised sequence of deliveries (new bars, identical re-deliveries, vendor
restatements, overlapping ranges, two sources, two securities) is applied to
two empty stores, one through each path. After every delivery the reports and
the complete table contents must be identical. The guarantees of the reference
(raw only, append-only versions, refusal of an out-of-order restatement, of a
duplicate date and of an unknown security) hold for the bulk path too.
"""
from __future__ import annotations

import random
from datetime import date, datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from app.db.database import Base
from app.models.security_master import SECURITY_MASTER_TABLES, RawPriceBar
from data.security_master.raw_prices import AdjustedPriceError, RawBar, RawPriceStore
from data.security_master.registry import SecurityRegistry


def _session():
    eng = create_engine("sqlite://")
    Base.metadata.create_all(eng, tables=[m.__table__ for m in SECURITY_MASTER_TABLES])
    return sessionmaker(bind=eng)()


def _rows(session):
    return sorted((r.security_id, r.source, r.bar_date, r.version, r.open, r.high, r.low, r.close, r.volume,
                   r.recorded_at) for r in session.query(RawPriceBar).all())


def _deliveries(seed: int, n: int = 40):
    rng = random.Random(seed)
    days = [date(2016, 1, 4) + timedelta(days=i) for i in range(90)]
    truth = {}                                    # (sid_index, source, day) -> values currently "true"
    t0 = datetime(2026, 1, 1)
    out = []
    for i in range(n):
        sid_i, source = rng.randrange(2), rng.choice(["alpaca:sip:raw", "alpaca:iex:raw"])
        lo = rng.randrange(len(days) - 5)
        span = days[lo:lo + rng.randrange(1, 30)]
        bars = []
        for d in span:
            k = (sid_i, source, d)
            if k not in truth or rng.random() < 0.15:          # new bar, or a vendor restatement
                c = round(rng.uniform(5, 500), 4)
                truth[k] = (c - 0.1, c + 0.5, c - 0.5, c, float(rng.randrange(1, 10**7)))
            bars.append(RawBar(d, *truth[k]))                   # otherwise: an identical re-delivery
        rng.shuffle(bars)                                       # order inside a delivery must not matter
        out.append((sid_i, source, bars, t0 + timedelta(hours=i)))
    return out


@pytest.mark.parametrize("seed", range(8))
def test_bulk_and_reference_store_identical_rows_and_reports(seed):
    ref_s, bulk_s = _session(), _session()
    ref_ids = [SecurityRegistry(ref_s).create_security("t") for _ in range(2)]
    bulk_ids = [SecurityRegistry(bulk_s).create_security("t") for _ in range(2)]
    assert ref_ids == bulk_ids
    ref, bulk = RawPriceStore(ref_s), RawPriceStore(bulk_s)
    totals = {"inserted": 0, "unchanged": 0, "restated": 0}
    for sid_i, source, bars, recorded in _deliveries(seed):
        a = ref.append_bars(ref_ids[sid_i], source, bars, price_basis="raw", recorded_at=recorded)
        b = bulk.append_bars_bulk(bulk_ids[sid_i], source, bars, price_basis="raw", recorded_at=recorded,
                                  insert_rows=7)          # small chunks: several INSERT statements per delivery
        assert (a.inserted, a.unchanged, a.restated) == (b.inserted, b.unchanged, b.restated)
        for k in totals:
            totals[k] += getattr(a, k)
        assert _rows(ref_s) == _rows(bulk_s)
    # The fixture really exercised every path.
    assert totals["inserted"] > 0 and totals["unchanged"] > 0 and totals["restated"] > 0
    ref_s.commit()
    bulk_s.commit()
    assert _rows(ref_s) == _rows(bulk_s)
    # Read-back through the store gives the same latest series and the same history.
    for sid in ref_ids:
        for source in ("alpaca:sip:raw", "alpaca:iex:raw"):
            assert ref.get_bars(sid, source) == bulk.get_bars(sid, source)


def test_bulk_refuses_adjusted_data_an_unknown_security_and_a_duplicate_date():
    s = _session()
    sid = SecurityRegistry(s).create_security("t")
    store = RawPriceStore(s)
    bar = RawBar(date(2016, 1, 4), 1, 2, 0.5, 1.5, 100)
    with pytest.raises(AdjustedPriceError):
        store.append_bars_bulk(sid, "yfinance", [bar], price_basis="adjusted")
    with pytest.raises(KeyError):
        store.append_bars_bulk("QS000000999", "alpaca:sip:raw", [bar], price_basis="raw")
    with pytest.raises(ValueError, match="duplicate bar date"):
        store.append_bars_bulk(sid, "alpaca:sip:raw", [bar, bar], price_basis="raw")
    assert s.query(RawPriceBar).count() == 0


def test_a_restatement_recorded_before_the_stored_version_is_refused_and_bulk_writes_nothing_of_it():
    s = _session()
    sid = SecurityRegistry(s).create_security("t")
    store = RawPriceStore(s)
    d1, d2 = date(2016, 1, 4), date(2016, 1, 5)
    store.append_bars_bulk(sid, "alpaca:sip:raw", [RawBar(d2, 1, 2, 0.5, 1.5, 100)], price_basis="raw",
                           recorded_at=datetime(2026, 1, 2))
    before = _rows(s)
    late = [RawBar(d1, 1, 2, 0.5, 1.5, 100), RawBar(d2, 9, 9, 9, 9, 9)]          # d1 new, d2 restated "earlier"
    with pytest.raises(ValueError, match="before version 1"):
        store.append_bars_bulk(sid, "alpaca:sip:raw", late, price_basis="raw", recorded_at=datetime(2026, 1, 1))
    assert _rows(s) == before                                 # validated first: not even d1 was written
    ref_s = _session()
    rsid = SecurityRegistry(ref_s).create_security("t")
    RawPriceStore(ref_s).append_bars(rsid, "alpaca:sip:raw", [RawBar(d2, 1, 2, 0.5, 1.5, 100)], price_basis="raw",
                                     recorded_at=datetime(2026, 1, 2))
    with pytest.raises(ValueError, match="before version 1"):          # the reference refuses it too
        RawPriceStore(ref_s).append_bars(rsid, "alpaca:sip:raw", late, price_basis="raw",
                                         recorded_at=datetime(2026, 1, 1))


def test_bulk_sees_rows_added_earlier_in_the_same_transaction():
    s = _session()
    sid = SecurityRegistry(s).create_security("t")
    store = RawPriceStore(s)
    bar = RawBar(date(2016, 1, 4), 1, 2, 0.5, 1.5, 100)
    store.append_bars(sid, "alpaca:sip:raw", [bar], price_basis="raw", recorded_at=datetime(2026, 1, 1))
    r = store.append_bars_bulk(sid, "alpaca:sip:raw", [bar], price_basis="raw", recorded_at=datetime(2026, 1, 2))
    assert (r.inserted, r.unchanged, r.restated) == (0, 1, 0)
    r = store.append_bars_bulk(sid, "alpaca:sip:raw", [RawBar(bar.bar_date, 1, 2, 0.5, 1.6, 100)],
                               price_basis="raw", recorded_at=datetime(2026, 1, 3))
    assert r.restated == 1
    assert [row.version for row in s.query(RawPriceBar).order_by(RawPriceBar.version)] == [1, 2]
