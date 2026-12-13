"""The full backfill stalled in ``ftd_tickers``: the conflict check compared every pair of
registry ticker windows, so a unit outgrew the research role's idle-in-transaction timeout.
Some 2015 FTD files also carry NUL bytes that PostgreSQL text cannot store."""
import io
import time
import zipfile
from datetime import date, timedelta

from data.providers.identifiers.sec_ftd import parse_ftd_zip
from data.security_master.ticker_intervals import TickerObservation, build_ticker_intervals


def _window(sid: str, ticker: str, k: int) -> TickerObservation:
    a = date(2016, 1, 1) + timedelta(days=15 * k)
    return TickerObservation(sid, ticker, a, a + timedelta(days=14), "sec_ftd", a + timedelta(days=30), "")


def test_conflict_search_scales_with_shared_tickers_not_all_pairs():
    obs = [_window(f"S{s}", f"T{s}", k) for s in range(5000) for k in range(10)]
    obs += [_window("X1", "DUP", 0), _window("X2", "DUP", 0)]
    t = time.perf_counter()
    build = build_ticker_intervals(obs, max_gap_days=0, max_edge_days=0)
    assert time.perf_counter() - t < 5            # all-pairs: 50k windows -> ~1.25e9 comparisons
    assert [(c.ticker, c.security_ids) for c in build.conflicts] == [("DUP", ("X1", "X2"))]


def test_ftd_zip_parser_drops_nul_bytes():
    text = ("SETTLEMENT DATE|CUSIP|SYMBOL|QUANTITY (FAILS)|DESCRIPTION|PRICE\n"
            "20150901|037833100|AAPL\x00|1000|APPLE INC\x00|112.34\n")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("cnsfails201509a.txt", text.encode("latin-1"))
    df, _ = parse_ftd_zip(buf.getvalue())
    assert df["symbol"].tolist() == ["AAPL"]
    assert not any("\x00" in v for v in df["description"])
