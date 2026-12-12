"""Append-only raw prices and separately versioned corporate actions."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pandas as pd
import pytest

from app.models.security_master import CorporateAction, ImmutableRecordError, RawPriceBar
from data.security_master.corporate_actions import ActionType, CorporateActionRecord, CorporateActionStore
from data.security_master.raw_prices import AdjustedPriceError, RawBar, RawPriceStore, bars_from_frame
from data.security_master.registry import SecurityRegistry

T1 = datetime(2024, 1, 10, 22, 0)
T2 = datetime(2024, 3, 1, 22, 0)
D = date(2024, 1, 2)


@pytest.fixture
def sid(sm_session):
    return SecurityRegistry(sm_session).create_security("test")


def bar(d: date, close: float, volume: float = 1000.0) -> RawBar:
    return RawBar(d, close - 0.5, close + 1.0, close - 1.0, close, volume)


# ---------------------------------------------------------------------------
# Raw prices
# ---------------------------------------------------------------------------

def test_append_is_idempotent(sm_session, sid):
    store = RawPriceStore(sm_session)
    bars = [bar(D, 100.0), bar(D + timedelta(days=1), 101.0)]
    first = store.append_bars(sid, "vendor", bars, price_basis="raw", recorded_at=T1)
    again = store.append_bars(sid, "vendor", bars, price_basis="raw", recorded_at=T2)
    assert (first.inserted, first.unchanged, first.restated) == (2, 0, 0)
    assert (again.inserted, again.unchanged, again.restated) == (0, 2, 0)
    assert sm_session.query(RawPriceBar).count() == 2


def test_vendor_restatement_is_a_new_version_and_the_old_one_stays(sm_session, sid):
    store = RawPriceStore(sm_session)
    store.append_bars(sid, "vendor", [bar(D, 100.0)], price_basis="raw", recorded_at=T1)
    report = store.append_bars(sid, "vendor", [bar(D, 99.5)], price_basis="raw", recorded_at=T2)
    assert (report.inserted, report.unchanged, report.restated) == (0, 0, 1)

    versions = store.versions(sid, "vendor", D)
    assert [(v, b.close, at) for v, b, at in versions] == [(1, 100.0, T1), (2, 99.5, T2)]
    assert store.get_bars(sid, "vendor")[0].close == 99.5
    # A run pinned to what was recorded before the restatement still reads the original.
    assert store.get_bars(sid, "vendor", recorded_as_of=T1)[0].close == 100.0
    assert store.get_bars(sid, "vendor", recorded_as_of=T1 - timedelta(days=1)) == []
    assert sm_session.query(RawPriceBar).count() == 2


def test_orm_refuses_to_rewrite_or_delete_a_bar(sm_session, sid):
    RawPriceStore(sm_session).append_bars(sid, "vendor", [bar(D, 100.0)], price_basis="raw", recorded_at=T1)
    sm_session.commit()
    row = sm_session.query(RawPriceBar).one()
    row.close = 1.0
    with pytest.raises(ImmutableRecordError):
        sm_session.flush()
    sm_session.rollback()
    sm_session.delete(sm_session.query(RawPriceBar).one())
    with pytest.raises(ImmutableRecordError):
        sm_session.flush()
    sm_session.rollback()
    assert sm_session.query(RawPriceBar).one().close == 100.0


def test_only_raw_price_basis_is_accepted(sm_session, sid):
    store = RawPriceStore(sm_session)
    for basis in ("adjusted", "unknown", ""):
        with pytest.raises(AdjustedPriceError):
            store.append_bars(sid, "yfinance", [bar(D, 100.0)], price_basis=basis)
    assert sm_session.query(RawPriceBar).count() == 0


def test_sources_are_separate_series_and_keyed_by_security(sm_session, sid):
    store = RawPriceStore(sm_session)
    other = SecurityRegistry(sm_session).create_security("test")
    store.append_bars(sid, "a", [bar(D, 100.0)], price_basis="raw", recorded_at=T1)
    store.append_bars(sid, "b", [bar(D, 100.02)], price_basis="raw", recorded_at=T1)
    store.append_bars(other, "a", [bar(D, 7.0)], price_basis="raw", recorded_at=T1)
    assert [b.close for b in store.get_bars(sid, "a")] == [100.0]
    assert [b.close for b in store.get_bars(sid, "b")] == [100.02]
    assert [b.close for b in store.get_bars(other, "a")] == [7.0]
    assert "symbol" not in {c.name for c in RawPriceBar.__table__.columns}


def test_append_guards(sm_session, sid):
    store = RawPriceStore(sm_session)
    with pytest.raises(KeyError):
        store.append_bars("QS999999999", "vendor", [bar(D, 1.0)], price_basis="raw")
    with pytest.raises(ValueError):
        store.append_bars(sid, "vendor", [bar(D, 1.0), bar(D, 2.0)], price_basis="raw")
    sm_session.rollback()
    sid2 = SecurityRegistry(sm_session).create_security("test")
    store.append_bars(sid2, "vendor", [bar(D, 100.0)], price_basis="raw", recorded_at=T2)
    with pytest.raises(ValueError):       # a restatement cannot be recorded before the version it restates
        store.append_bars(sid2, "vendor", [bar(D, 99.0)], price_basis="raw", recorded_at=T1)


def test_timezone_aware_recorded_at_is_stored_as_utc(sm_session, sid):
    store = RawPriceStore(sm_session)
    ist = timezone(timedelta(hours=5, minutes=30))
    store.append_bars(sid, "vendor", [bar(D, 100.0)], price_basis="raw",
                      recorded_at=datetime(2024, 1, 11, 3, 30, tzinfo=ist))
    assert store.versions(sid, "vendor", D)[0][2] == datetime(2024, 1, 10, 22, 0)
    assert len(store.get_bars(sid, "vendor", recorded_as_of=datetime(2024, 1, 10, 22, 0, tzinfo=timezone.utc))) == 1


def test_date_range_read(sm_session, sid):
    store = RawPriceStore(sm_session)
    store.append_bars(sid, "vendor", [bar(D + timedelta(days=i), 100.0 + i) for i in range(5)],
                      price_basis="raw", recorded_at=T1)
    got = store.get_bars(sid, "vendor", start=D + timedelta(days=1), end=D + timedelta(days=3))
    assert [b.close for b in got] == [101.0, 102.0, 103.0]


def test_bars_from_frame_counts_null_rows_instead_of_guessing():
    df = pd.DataFrame({
        "date": pd.to_datetime(["2024-01-03", "2024-01-02", "2024-01-04"]),
        "open": [2.0, 1.0, 3.0], "high": [2.0, 1.0, 3.0], "low": [2.0, 1.0, 3.0],
        "close": [2.0, 1.0, float("nan")], "volume": [20.0, 10.0, 30.0],
    })
    bars, skipped = bars_from_frame(df)
    assert skipped == 1
    assert [(b.bar_date, b.close) for b in bars] == [(date(2024, 1, 2), 1.0), (date(2024, 1, 3), 2.0)]
    assert bars_from_frame(pd.DataFrame()) == ([], 0)


# ---------------------------------------------------------------------------
# Corporate actions
# ---------------------------------------------------------------------------

def div(amount: float, known: date, *, key="div-2024q1", ex=date(2024, 2, 9), **kw) -> CorporateActionRecord:
    return CorporateActionRecord(action_key=key, action_type=ActionType.CASH_DIVIDEND, effective_date=ex,
                                 known_at=known, source="issuer-pr", cash_amount=amount, **kw)


def test_actions_live_in_their_own_table_not_on_price_rows():
    assert "security_corporate_actions" == CorporateAction.__tablename__
    bar_cols = {c.name for c in RawPriceBar.__table__.columns}
    assert not bar_cols & {"adj_close", "split_factor", "dividend", "cash_amount", "ratio"}
    cols = {c.name for c in CorporateAction.__table__.columns}
    assert {"effective_date", "known_at", "version", "recorded_at"} <= cols


def test_revision_is_a_new_version_and_known_as_of_picks_what_was_knowable(sm_session, sid):
    store = CorporateActionStore(sm_session)
    assert store.record(sid, div(0.24, date(2024, 1, 25))) == 1
    assert store.record(sid, div(0.24, date(2024, 1, 25))) == 1          # identical: no-op
    assert store.record(sid, div(0.25, date(2024, 2, 1))) == 2           # amount revised
    assert sm_session.query(CorporateAction).count() == 2

    assert store.known_as_of(sid, date(2024, 1, 24)) == []
    (early,) = store.known_as_of(sid, date(2024, 1, 31))
    (late,) = store.known_as_of(sid, date(2024, 2, 1))
    assert (early.cash_amount, early.version) == (0.24, 1)
    assert (late.cash_amount, late.version) == (0.25, 2)
    assert [v.cash_amount for v in store.versions(sid, "div-2024q1")] == [0.24, 0.25]


def test_cancellation_is_a_version_and_only_hides_the_action_once_known(sm_session, sid):
    store = CorporateActionStore(sm_session)
    store.record(sid, div(0.24, date(2024, 1, 25)))
    assert store.cancel(sid, "div-2024q1", date(2024, 2, 5), "issuer-pr") == 2
    assert len(store.known_as_of(sid, date(2024, 2, 4))) == 1
    assert store.known_as_of(sid, date(2024, 2, 5)) == []
    assert sm_session.query(CorporateAction).count() == 2
    with pytest.raises(KeyError):
        store.cancel(sid, "nope", date(2024, 2, 5), "x")


def test_action_rows_cannot_be_updated(sm_session, sid):
    CorporateActionStore(sm_session).record(sid, div(0.24, date(2024, 1, 25)))
    sm_session.commit()
    sm_session.query(CorporateAction).one().cash_amount = 9.0
    with pytest.raises(ImmutableRecordError):
        sm_session.flush()
    sm_session.rollback()


def test_revision_cannot_be_known_before_the_version_it_revises(sm_session, sid):
    store = CorporateActionStore(sm_session)
    store.record(sid, div(0.24, date(2024, 1, 25)))
    with pytest.raises(ValueError):
        store.record(sid, div(0.30, date(2024, 1, 10)))


def test_every_action_type_is_storable_and_validated(sm_session, sid):
    store = CorporateActionStore(sm_session)
    k = date(2024, 1, 2)
    actions = [
        CorporateActionRecord("split", ActionType.SPLIT, date(2024, 6, 10), k, "s", ratio=10.0),
        CorporateActionRecord("cash", ActionType.CASH_DIVIDEND, date(2024, 2, 9), k, "s", cash_amount=0.24),
        CorporateActionRecord("stock", ActionType.STOCK_DIVIDEND, date(2024, 3, 1), k, "s", ratio=0.05),
        CorporateActionRecord("spin", ActionType.SPIN_OFF, date(2024, 4, 1), k, "s", distribution_value=3.5,
                              counterparty_security_id="QS000000009"),
        CorporateActionRecord("sym", ActionType.SYMBOL_CHANGE, date(2024, 5, 1), k, "s", old_symbol="FB",
                              new_symbol="META"),
        CorporateActionRecord("merger", ActionType.MERGER, date(2024, 7, 1), k, "s", cash_amount=54.2),
    ]
    for a in actions:
        store.record(sid, a)
    got = store.known_as_of(sid, date(2024, 12, 31))
    assert {a.action_type for a in got} == set(ActionType)
    assert [a.effective_date for a in got] == sorted(a.effective_date for a in got)

    for bad in (
        dict(action_type=ActionType.SPLIT, ratio=0.0),
        dict(action_type=ActionType.SPLIT),
        dict(action_type=ActionType.STOCK_DIVIDEND, ratio=-0.1),
        dict(action_type=ActionType.CASH_DIVIDEND),
        dict(action_type=ActionType.CASH_DIVIDEND, cash_amount=-1.0),
        dict(action_type=ActionType.SPIN_OFF, distribution_value=-1.0),
        dict(action_type=ActionType.SYMBOL_CHANGE),
    ):
        with pytest.raises(ValueError):
            CorporateActionRecord(action_key="x", effective_date=k, known_at=k, source="s", **bad)
    with pytest.raises(KeyError):
        store.record("QS999999999", actions[0])
