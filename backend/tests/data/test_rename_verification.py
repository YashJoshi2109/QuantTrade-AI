"""The live rename verification runner, against the fake transport. No network."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from alpaca_fake import Company, FakeAlpaca, make_http
from app.models.security_lifecycle import AliasTransition
from app.models.security_master import RawPriceBar
from data.experiments.rename_verification import RENAMES, run_rename_verification, summary, to_markdown
from data.providers.ohlcv.alpaca import AlpacaRawProvider
from scripts.alpaca_rename_verification import main, scratch_session

D = date
START = D(2016, 1, 4)


def now():
    return datetime(2026, 12, 3, 15, 0, tzinfo=timezone.utc)


def world(skip=()) -> FakeAlpaca:
    companies = [Company([(old, None, D.fromisoformat(c) - timedelta(days=1)), (new, D.fromisoformat(c), None)],
                         START, D(2026, 12, 2)) for old, new, c in RENAMES if old not in skip]
    companies.append(Company([("BBBY", None, D(2023, 5, 2))], START, D(2023, 5, 2), base=20.0))
    companies.append(Company([("BYON", None, D(2025, 8, 28)), ("BBBY", D(2025, 8, 29), None)], START,
                             D(2026, 12, 2), base=45.0))
    return FakeAlpaca(companies)


def test_three_renames_verify_and_the_reused_ticker_is_refused():
    fake = world()
    session = scratch_session()
    rows = run_rename_verification(session, AlpacaRawProvider(make_http(fake), now=now), now=now)
    assert [(r.case.split(" (")[0], r.result, r.verdict) for r in rows] == [
        ("FB -> META", "verified", "pass"), ("ANTM -> ELV", "verified", "pass"), ("SQ -> XYZ", "verified", "pass"),
        ("BBBY reused", "refused", "pass")]
    assert len(fake.calls) == 9 and {c["path"] for c in fake.calls} == {"/v2/stocks/bars"}
    assert all(c["params"]["adjustment"] == "raw" for c in fake.calls)
    assert {c["params"]["symbols"] for c in fake.calls} == {"FB", "META", "ANTM", "ELV", "SQ", "XYZ"}   # no BBBY
    assert session.query(AliasTransition).count() == 3 and session.query(RawPriceBar).count() == 180
    sq = rows[2]
    assert [c["outcome"] for c in sq.checks] == ["pass"] * 4 and len(sq.requests) == 3
    assert any("2025-01-17 and 2025-01-21 are consecutive trading sessions" in f for f in sq.facts)
    assert any("re-run: changed=False" in f for f in sq.facts)
    assert any("registry detection over both securities: 0 transition(s)" in f for f in rows[3].facts)
    table = to_markdown(rows)
    assert table.count("\n") == 5 and "PKFAKE" not in table and summary(rows)["all_pass"] is True
    session.close()


def test_a_rename_the_vendor_cannot_serve_yet_is_reported_as_waiting_not_passed():
    fake = world()
    fake.empty_symbols = {"XYZ"}
    session = scratch_session()
    rows = run_rename_verification(session, AlpacaRawProvider(make_http(fake), now=now), now=now)
    assert (rows[2].result, rows[2].verdict) == ("reconciling", "inconclusive")
    assert any("next attempt not before 2026-12-03 16:00:00" in f for f in rows[2].facts)
    assert summary(rows)["all_pass"] is False
    assert session.query(RawPriceBar).count() == 120          # only the two verified renames
    session.close()


def test_the_script_requests_nothing_without_credentials(monkeypatch, capsys):
    from app.config import settings

    monkeypatch.setattr(settings, "ALPACA_API_KEY", None)
    monkeypatch.setattr(settings, "ALPACA_SECRET_KEY", None)
    assert main([]) == 2
    assert "Nothing was requested" in capsys.readouterr().out


def test_the_raw_and_results_directory_is_ignored_by_version_control():
    """backend/data/raw holds vendor responses and experiment results. The root
    rule ``data/raw/`` is anchored at the repository root and does not cover it."""
    from pathlib import Path

    from data.config import BASE_DIR, FreeDataConfig

    rules = (Path(BASE_DIR).parent / ".gitignore").read_text().splitlines()
    assert "backend/data/raw/" in rules
    assert FreeDataConfig().raw_ohlcv_alpaca.startswith(str(BASE_DIR / "data/raw"))
