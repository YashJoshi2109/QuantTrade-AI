"""A realised session move must never be presented as a prediction."""
import asyncio
from datetime import datetime, timezone
from unittest.mock import patch, MagicMock, AsyncMock

import pytest

import app.api.enhanced_endpoints as ee
from app.services import canonical_quote as cq

# Wed 2026-12-02 11:00 ET, regular session in progress.
NOW = datetime(2026, 12, 2, 16, 0, tzinfo=timezone.utc)
TODAY_PRINT = "2026-12-02T15:30:00+00:00"


def _q(pct, market_time=TODAY_PRINT, source="yahoo_direct"):
    """Raw provider payload (what cache.get_quote canonicalises) moving `pct`% from 100."""
    q = {"symbol": "X", "price": round(100 * (1 + pct / 100), 4), "previous_close": 100.0,
         "change_percent": pct, "data_source": source}
    if market_time is not None:
        q["market_time"] = market_time
    return q


def _quote_cache(quotes):
    cache = MagicMock()

    async def get_quote(sym, force_refresh=False):
        return quotes.get(sym, {"unavailable": True})

    cache.get_quote = AsyncMock(side_effect=get_quote)
    return cache


def _run(quotes, promoted=False, payload=None, now=NOW):
    syms = list(quotes)
    with patch.object(cq, "_now", return_value=now), patch.object(ee, "_alert_symbols_and_names", return_value=(syms, {s: None for s in syms})), \
         patch.object(ee, "QuoteCacheService", return_value=_quote_cache(quotes)), \
         patch.object(ee, "ml_model_promoted", return_value=promoted), \
         patch.object(ee, "fetch_stock_prediction_payload", return_value=payload):
        return asyncio.run(
            ee.get_prediction_alerts(
                min_confidence=0.65, min_abs_return=2.0, max_symbols=12,
                current_user=None, db=MagicMock(),
            )
        )


def test_unpromoted_items_are_session_moves_without_forecast_fields():
    out = _run({"NVDA": _q(3.0), "AAPL": _q(-1.2)})
    assert {a.symbol for a in out} == {"NVDA", "AAPL"}
    for a in out:
        assert a.kind == "session_move"
        assert a.confidence is None
        assert a.expected_return is None
        assert a.change_percent is not None


def test_old_confidence_formula_is_gone():
    out = _run({"NVDA": _q(3.0)})
    a = out[0]
    assert a.confidence is None and a.expected_return is None
    assert a.change_percent == 3.0
    dumped = a.model_dump() if hasattr(a, "model_dump") else a.dict()
    assert dumped["confidence"] is None
    assert "prediction" not in a.message.lower() and "may " not in a.message.lower()
    assert "up 3.00%" in a.message and "today" in a.message


def test_session_moves_sorted_by_severity_then_size():
    out = _run({"A": _q(0.9), "B": _q(-3.5), "C": _q(2.0)})
    assert [a.symbol for a in out] == ["B", "C", "A"]


def test_promoted_model_path_unchanged():
    payload = {"predictions": [
        {"direction": "up", "expected_return": 4.5, "confidence": 0.85, "timeframe": "7d"},
        {"direction": "up", "expected_return": 0.5, "confidence": 0.9, "timeframe": "1d"},
    ]}
    out = _run({"NVDA": _q(3.0)}, promoted=True, payload=payload)
    assert len(out) == 1
    a = out[0]
    assert a.kind == "model"
    assert a.confidence == 0.85 and a.expected_return == 4.5
    assert a.severity == "high" and a.direction == "UP"
    assert "(model)" in a.message


def test_mixed_model_and_session_moves_sorted_together():
    payload = {"predictions": [
        {"direction": "up", "expected_return": 3.2, "confidence": 0.72, "timeframe": "7d"},  # medium
    ]}

    def payload_for(sym, horizons=None):
        return payload if sym == "NVDA" else None

    quotes = {"NVDA": _q(0.1), "TSLA": _q(5.0), "AMD": _q(0.8)}
    syms = list(quotes)
    with patch.object(cq, "_now", return_value=NOW), \
         patch.object(ee, "_alert_symbols_and_names", return_value=(syms, {s: None for s in syms})), \
         patch.object(ee, "QuoteCacheService", return_value=_quote_cache(quotes)), \
         patch.object(ee, "ml_model_promoted", return_value=True), \
         patch.object(ee, "fetch_stock_prediction_payload", side_effect=payload_for):
        out = asyncio.run(ee.get_prediction_alerts(
            min_confidence=0.65, min_abs_return=2.0, max_symbols=12, current_user=None, db=MagicMock()))
    # high session move first, then the medium model item (confidence), then the low move
    assert [(a.symbol, a.kind) for a in out] == [("TSLA", "session_move"), ("NVDA", "model"), ("AMD", "session_move")]
    assert out[0].confidence is None and out[1].confidence == 0.72


def test_non_finite_change_percent_is_skipped_through_the_real_route():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.db.database import get_db
    from app.api.auth import get_current_user

    canonical_nan = {**_q(3.0), "quote_version": cq.QUOTE_VERSION, "change_percent": float("nan"),
                     "regular": {"session_date": "2026-12-02", "change_percent": float("nan")},
                     "session_source": "provider_print"}
    quotes = {"BAD": _q(float("nan")), "INF": _q(float("inf")), "CAN": canonical_nan, "NVDA": _q(3.0)}
    app = FastAPI()
    app.include_router(ee.router)
    app.dependency_overrides[get_db] = lambda: MagicMock()
    app.dependency_overrides[get_current_user] = lambda: None
    route = next(r.path for r in ee.router.routes if r.path.endswith("/alerts/predictions"))
    syms = list(quotes)
    with patch.object(cq, "_now", return_value=NOW), \
         patch.object(ee, "_alert_symbols_and_names", return_value=(syms, {s: None for s in syms})), \
         patch.object(ee, "QuoteCacheService", return_value=_quote_cache(quotes)), \
         patch.object(ee, "ml_model_promoted", return_value=False):
        resp = TestClient(app).get(route)
    assert resp.status_code == 200
    body = resp.json()
    assert [a["symbol"] for a in body] == ["NVDA"]
    assert body[0]["kind"] == "session_move"
    assert body[0]["confidence"] is None and body[0]["expected_return"] is None
    assert body[0]["session_date"] == "2026-12-02"


def _utc(y, m, d, h, mi=0):
    return datetime(y, m, d, h, mi, tzinfo=timezone.utc)


# (id, now, market_time, expected session_date or None when the item must not be emitted)
SESSION_CASES = [
    ("regular-session", NOW, TODAY_PRINT, "2026-12-02"),
    ("weekend-friday-close", _utc(2026, 12, 5, 15), "2026-12-04T21:00:00+00:00", "2026-12-04"),
    ("holiday-prior-close", _utc(2026, 11, 26, 15), "2026-11-25T21:00:00+00:00", "2026-11-25"),
    ("early-close-after-1pm", _utc(2026, 11, 27, 19, 30), "2026-11-27T18:00:00+00:00", "2026-11-27"),
    ("premarket-prior-close", _utc(2026, 12, 3, 13), "2026-12-02T21:00:00+00:00", "2026-12-02"),
    ("after-hours", _utc(2026, 12, 2, 22), "2026-12-02T21:00:00+00:00", "2026-12-02"),
    ("overnight-after-midnight-et", _utc(2026, 12, 3, 5, 30), "2026-12-02T21:00:00+00:00", "2026-12-02"),
    ("other-timezone-iso", NOW, "2026-12-02T07:30:00-08:00", "2026-12-02"),
    ("epoch-int", NOW, int(_utc(2026, 12, 2, 15, 30).timestamp()), "2026-12-02"),
    ("epoch-float", NOW, float(_utc(2026, 12, 2, 15, 30).timestamp()), "2026-12-02"),
    ("missing-market-time", NOW, None, None),
    ("unparseable-market-time", NOW, "not a time", None),
    ("stale-previous-session-during-regular", _utc(2026, 12, 7, 15), "2026-12-04T21:00:00+00:00", None),
    ("stale-two-sessions-back-after-close", _utc(2026, 12, 3, 22), "2026-12-01T21:00:00+00:00", None),
]


@pytest.mark.parametrize("now,mt,expected", [c[1:] for c in SESSION_CASES], ids=[c[0] for c in SESSION_CASES])
def test_session_move_is_dated_to_the_quotes_own_session(now, mt, expected):
    with patch.object(cq, "_now", return_value=now):
        got = ee._session_move(_q(3.0, mt), now)
    assert (got[1] if got else None) == expected


@pytest.mark.parametrize("mt", ["2026-12-02", "2026-12-02T00:00:00"], ids=["date-only", "naive-midnight"])
def test_date_only_and_naive_stamps_never_get_a_wrong_date(mt):
    # The app reads these as UTC (canonical_quote.parse_ts), so the date can come out a day early.
    # The only acceptable outcomes are the right session or no item; never "today" for an older one.
    now = _utc(2026, 12, 2, 22)
    with patch.object(cq, "_now", return_value=now):
        got = ee._session_move(_q(3.0, mt), now)
    assert got is None or got[1] == "2026-12-02"


def test_session_date_is_the_quotes_not_the_wall_clock():
    with patch.object(cq, "_now", return_value=_utc(2026, 12, 5, 15)):
        got = ee._session_move(_q(3.0, "2026-12-04T21:00:00+00:00"), _utc(2026, 12, 5, 15))
    assert got[1] == "2026-12-04"


def test_stale_quote_is_not_emitted_by_the_endpoint():
    mon = _utc(2026, 12, 7, 15)  # Monday, regular session
    out = _run({"OLD": _q(5.0, "2026-12-04T21:00:00+00:00"), "NEW": _q(3.0, "2026-12-07T14:50:00+00:00")}, now=mon)
    assert [a.symbol for a in out] == ["NEW"]
    out = _run({"OLD": _q(5.0, "2026-12-01T21:00:00+00:00"), "NEW": _q(3.0)})
    assert [a.symbol for a in out] == ["NEW"]
    assert out[0].session_date == "2026-12-02"


# (id, now, market_time, session_live, session_date, message)
MESSAGE_CASES = [
    ("live", NOW, TODAY_PRINT, True, "2026-12-02", "NVDA up 3.00% today (live quote)"),
    ("after-hours-same-day", _utc(2026, 12, 2, 22), "2026-12-02T21:00:00+00:00", False, "2026-12-02",
     "NVDA up 3.00% today (at the close)"),
    ("weekend", _utc(2026, 12, 5, 15), "2026-12-04T21:00:00+00:00", False, "2026-12-04",
     "NVDA up 3.00% on Fri, Dec 4 (at the close)"),
    ("holiday", _utc(2026, 11, 26, 15), "2026-11-25T21:00:00+00:00", False, "2026-11-25",
     "NVDA up 3.00% on Wed, Nov 25 (at the close)"),
    ("pre-market", _utc(2026, 12, 3, 13), "2026-12-02T21:00:00+00:00", False, "2026-12-02",
     "NVDA up 3.00% on Wed, Dec 2 (at the close)"),
]


@pytest.mark.parametrize("now,mt,live,sdate,msg", [c[1:] for c in MESSAGE_CASES], ids=[c[0] for c in MESSAGE_CASES])
def test_message_and_live_flag_follow_the_session(now, mt, live, sdate, msg):
    out = _run({"NVDA": _q(3.0, mt)}, now=now)
    assert len(out) == 1
    assert out[0].message == msg
    assert out[0].session_live is live
    assert out[0].session_date == sdate


def test_down_move_message_when_not_today():
    out = _run({"NVDA": _q(-3.0, "2026-12-04T21:00:00+00:00")}, now=_utc(2026, 12, 5, 15))
    assert out[0].message == "NVDA down 3.00% on Fri, Dec 4 (at the close)"


def test_session_date_after_utc_midnight_but_before_et_midnight_is_still_today():
    # 2026-12-03 02:00Z is 21:00 ET on Dec 2: the message must say "today", not name Dec 3.
    out = _run({"NVDA": _q(3.0, "2026-12-02T21:00:00+00:00")}, now=_utc(2026, 12, 3, 2))
    assert out[0].message.endswith("today (at the close)")


# ---- boundaries: 15:59 vs 16:00 ET, 12:59 vs 13:00 ET on an early-close day -------------------
BOUNDARY_CASES = [
    # id, now, market_time, live, message suffix
    ("1559-et", _utc(2026, 12, 2, 20, 59), "2026-12-02T20:58:00+00:00", True, "today (live quote)"),
    ("1600-et", _utc(2026, 12, 2, 21, 0), "2026-12-02T21:00:00+00:00", False, "today (at the close)"),
    ("early-1259-et", _utc(2026, 11, 27, 17, 59), "2026-11-27T17:58:00+00:00", True, "today (live quote)"),
    ("early-1300-et", _utc(2026, 11, 27, 18, 0), "2026-11-27T18:00:00+00:00", False, "today (at the close)"),
]


@pytest.mark.parametrize("now,mt,live,suffix", [c[1:] for c in BOUNDARY_CASES], ids=[c[0] for c in BOUNDARY_CASES])
def test_close_boundaries(now, mt, live, suffix):
    out = _run({"NVDA": _q(3.0, mt)}, now=now)
    assert len(out) == 1
    assert out[0].session_live is live
    assert out[0].message.endswith(suffix)


# ---- already-canonical (v3) Public payloads: the regular-session percent, never the extended one ----
def _public_v3(now, printed, session):
    raw = {"symbol": "X", "price": 109.5, "previous_close": 103.0, "market_time": printed, "session": session,
           "reference_close": 103.0, "reference_prior_close": 100.0, "reference_close_date": "2026-12-02",
           "data_source": "public"}
    c = cq.canonicalize(raw, now)
    assert c["quote_version"] == cq.QUOTE_VERSION and c["extended"]["change_percent"] > 6
    return c


@pytest.mark.parametrize("now,printed,session,live", [
    (_utc(2026, 12, 2, 22, 30), "2026-12-02T22:20:00+00:00", "after-hours", False),
    (_utc(2026, 12, 3, 13, 0), "2026-12-03T12:30:00+00:00", "pre-market", False),
], ids=["after-hours", "pre-market"])
def test_canonical_v3_public_payload_uses_regular_percent(now, printed, session, live):
    out = _run({"NVDA": _public_v3(now, printed, session)}, now=now)
    assert len(out) == 1
    assert out[0].change_percent == 3.0
    assert out[0].session_date == "2026-12-02"
    assert out[0].session_live is live
    assert "6.31" not in out[0].message and "9.5" not in out[0].message


# ---- silent drops are logged once, with counts ------------------------------------------------
import logging  # noqa: E402


@pytest.fixture
def skip_log(caplog):
    lg = logging.getLogger(ee.__name__)
    lg.addHandler(caplog.handler)
    old = (lg.level, lg.propagate)
    lg.setLevel(logging.INFO)
    lg.propagate = False  # the handler is attached directly; avoid a second copy via root
    ee._alert_skip_last_log = None
    yield caplog
    lg.removeHandler(caplog.handler)
    lg.setLevel(old[0])
    lg.propagate = old[1]
    ee._alert_skip_last_log = None


def _route_get(quotes, now=NOW):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.db.database import get_db
    from app.api.auth import get_current_user

    app = FastAPI()
    app.include_router(ee.router)
    app.dependency_overrides[get_db] = lambda: MagicMock()
    app.dependency_overrides[get_current_user] = lambda: None
    route = next(r.path for r in ee.router.routes if r.path.endswith("/alerts/predictions"))
    syms = list(quotes)
    with patch.object(cq, "_now", return_value=now), \
         patch.object(ee, "_alert_symbols_and_names", return_value=(syms, {s: None for s in syms})), \
         patch.object(ee, "QuoteCacheService", return_value=_quote_cache(quotes)), \
         patch.object(ee, "ml_model_promoted", return_value=False):
        return TestClient(app).get(route)


@pytest.mark.parametrize("source", ["fmp", "twelve_data", "tradingview", "robinhood"])
def test_undated_quote_from_each_source_yields_no_item(source):
    resp = _route_get({"X": _q(4.0, None, source=source)})
    assert resp.status_code == 200 and resp.json() == []


def test_skips_are_logged_once_with_counts_and_rate_limited(skip_log):
    clock = [1000.0]
    quotes = {
        "A": _q(4.0, None, "fmp"), "B": _q(4.0, None, "fmp"), "C": _q(4.0, None, "fmp"),
        "D": _q(4.0, None, "twelve_data"),
        "E": _q(4.0, "2026-12-01T21:00:00+00:00"),  # older session
        "F": _q(3.0),  # fine
    }
    with patch.object(ee, "_alert_skip_clock", lambda: clock[0]):
        resp = _route_get(quotes)
        assert [a["symbol"] for a in resp.json()] == ["F"]
        lines = [r.getMessage() for r in skip_log.records if "cannot be dated" in r.getMessage()]
        assert lines == ["alerts: skipped 5 quote(s) that cannot be dated to the current session "
                         "(undated: fmp 3, twelve_data 1; older_session: 1)"]
        clock[0] += 299
        _route_get(quotes)
        assert len([r for r in skip_log.records if "cannot be dated" in r.getMessage()]) == 1
        clock[0] += 2
        _route_get(quotes)
        assert len([r for r in skip_log.records if "cannot be dated" in r.getMessage()]) == 2


def test_no_log_when_nothing_was_skipped_for_dating(skip_log):
    _route_get({"F": _q(3.0), "N": _q(float("nan"))})
    assert not [r for r in skip_log.records if "cannot be dated" in r.getMessage()]
