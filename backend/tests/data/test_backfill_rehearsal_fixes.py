"""Fixes from the local dress rehearsal of the research pipeline (2026-12-11). Offline only.

* ``RESEARCH_BACKFILL_ONLY_CUSIPS`` restricts a plan to a handful of securities (a pilot)
* ``RESEARCH_BACKFILL_DATA_DIR`` keeps the worker's vendor files outside the checkout
* the SEC stage refuses up front when the User-Agent has no contact address (SEC answers 403)
* the newest stored 13(f) list, not the registry's newest first-seen date, decides whether an
  OpenFIGI ticker observation is recent enough (a long-listed universe looked years stale)
* a raw-bars unit parked for want of a symbol takes the new decision when evidence changes
* one ticker Alpaca rejects with HTTP 400 no longer fails every symbol batched with it
"""
from __future__ import annotations

import json
from datetime import date

import pytest

import identifier_fakes as fk
from alpaca_fake import Company, FakeAlpaca, FakeResponse, make_http, now_fn
from app.models.security_master import Security, SecurityIdentifierMapping
from data.backfill.__main__ import free_data_config
from data.backfill.config import BackfillConfig, BackfillConfigError, load_config
from data.backfill.models import PARKED, PENDING, BackfillAttempt, BackfillUnit
from data.backfill.plan import PlanStore, Result, UnitSpec
from data.backfill.stages import OPENFIGI, RAW_BARS, REGISTRY, SEC_LISTS, choose_request_symbols
from data.providers.identifiers.sec_download import sec_user_agent_problem
from data.providers.ohlcv.alpaca import AlpacaRawProvider
from data.providers.outcome import FetchStatus
from test_backfill_end_to_end import World

pytest.importorskip("pdfplumber")


# ---------------------------------------------------------------------------
# settings
# ---------------------------------------------------------------------------

def test_only_cusips_takes_a_list_or_a_file_and_refuses_what_is_not_a_cusip(tmp_path):
    assert load_config({}).only_cusips == ()
    cfg = load_config({"RESEARCH_BACKFILL_ONLY_CUSIPS": "594918104, 037833100 037833100"})
    assert cfg.only_cusips == ("037833100", "594918104")
    f = tmp_path / "pilot.txt"
    f.write_text("# pilot universe\n037833100  # apple\n67066g104\n")
    assert load_config({"RESEARCH_BACKFILL_ONLY_CUSIPS": f"@{f}"}).only_cusips == ("037833100", "67066G104")
    with pytest.raises(BackfillConfigError, match="not 9-character CUSIPs: AAPL"):
        load_config({"RESEARCH_BACKFILL_ONLY_CUSIPS": "AAPL"})
    with pytest.raises(BackfillConfigError, match="cannot read"):
        load_config({"RESEARCH_BACKFILL_ONLY_CUSIPS": f"@{tmp_path / 'missing.txt'}"})
    assert cfg.to_dict()["only_cusips"] == ["037833100", "594918104"]


def test_the_data_dir_moves_every_worker_file_out_of_the_checkout(tmp_path):
    default = free_data_config(BackfillConfig())
    assert default.security_lists_dir.endswith("backend/data/processed/security_lists")
    moved = free_data_config(load_config({"RESEARCH_BACKFILL_DATA_DIR": str(tmp_path / "vendor")}))
    root = str((tmp_path / "vendor").resolve())
    for path in (moved.raw_sec_13f_lists, moved.raw_openfigi, moved.security_lists_dir, moved.raw_sec_form_index,
                 moved.raw_sec_ftd, moved.raw_ohlcv_alpaca, moved.raw_sec_filings):   # raw_sec_filings: sector_sic (#248)
        assert path.startswith(root), path


# ---------------------------------------------------------------------------
# SEC User-Agent
# ---------------------------------------------------------------------------

def test_a_user_agent_without_a_real_contact_address_is_named_as_the_problem():
    assert "no User-Agent" in sec_user_agent_problem("")
    assert "no contact e-mail" in sec_user_agent_problem("QuantTrade-AI research rehearsal")
    assert "placeholder" in sec_user_agent_problem("QuantTradeAI research@example.com")
    assert sec_user_agent_problem("Jane Doe jane@quanttrade.test") is None


def test_the_sec_stage_refuses_before_any_request_when_sec_would_answer_403(tmp_path, monkeypatch):
    monkeypatch.delenv("EDGAR_USER_AGENT", raising=False)
    w = World(tmp_path)
    w.lists.list_provider.downloader.user_agent = "QuantTrade-AI research rehearsal"
    report = w.job().run([SEC_LISTS])
    assert "no contact e-mail" in report.refused[SEC_LISTS] and w.sec.calls == []
    assert w.units(SEC_LISTS) == []
    w.engine.dispose()


# ---------------------------------------------------------------------------
# a pilot on a few CUSIPs
# ---------------------------------------------------------------------------

def test_only_cusips_limits_openfigi_and_the_registry_to_the_pilot(tmp_path):
    w = World(tmp_path, only_cusips=(fk.ALPHA,))
    report = w.job().run([SEC_LISTS, OPENFIGI, REGISTRY])
    assert report.refused == {}
    asked = [json.loads(u.payload)["cusips"] for u in w.units(OPENFIGI)]
    assert asked == [[fk.ALPHA]]
    assert [json.loads(u.payload)["cusips"] for u in w.units(REGISTRY)] == [[fk.ALPHA]]
    s = w.factory()
    cusips = {m.value for m in s.query(SecurityIdentifierMapping).filter_by(id_type="cusip")}
    s.close()
    assert cusips == {fk.ALPHA}
    w.engine.dispose()


# ---------------------------------------------------------------------------
# request symbol: the newest stored list
# ---------------------------------------------------------------------------

def _security_on_every_list_since_2016(session, sid="QS000000001"):
    """The registry shape of a CUSIP that has been on every 13(f) list since 2016: one open
    interval from its FIRST list, and an OpenFIGI ticker observed today."""
    session.add(Security(security_id=sid, origin_source="test"))
    session.add(SecurityIdentifierMapping(
        security_id=sid, id_type="cusip", value="037833100", valid_from=date(2016, 3, 15), valid_to=None,
        known_at=date(2016, 4, 30), source="sec_13f_list", validation_status="validated",
        mapping_key="cusip|037833100||2016-03-15"))
    session.add(SecurityIdentifierMapping(
        security_id=sid, id_type="ticker", value="AAPL", exchange="US", valid_from=date(2026, 12, 11),
        valid_to=date(2026, 12, 11), known_at=date(2026, 12, 11), source="openfigi",
        validation_status="unvalidated", mapping_key="ticker|AAPL|US|2026-12-11"))
    session.flush()
    return sid


def test_a_long_listed_security_gets_its_symbol_when_the_newest_list_is_recent(tmp_path):
    w = World(tmp_path)
    s = w.factory()
    sid = _security_on_every_list_since_2016(s)
    stale = choose_request_symbols(s)[sid]
    assert stale.symbol is None and "2016-03-15, more than 200 days" in stale.reason
    fresh = choose_request_symbols(s, newest_list=date(2026, 9, 15))[sid]
    assert (fresh.symbol, fresh.asof, fresh.basis) == ("AAPL", "2026-12-11", "openfigi_observation")
    # A newest list that is itself too old still refuses.
    assert choose_request_symbols(s, newest_list=date(2025, 12, 15))[sid].symbol is None
    s.close()
    w.engine.dispose()


def test_a_unit_parked_without_a_symbol_is_replanned_when_the_decision_changes(tmp_path):
    w = World(tmp_path)
    s = w.factory()
    plan = PlanStore(s, "p")
    key, src = "bars:QS000000001:2016-01-04:2026-12-10", "alpaca:sip:raw"
    none = {"symbol": None, "asof": None, "basis": "", "reason": "stale"}
    plan.add_units([UnitSpec(RAW_BARS, key, src, none, security_id="QS000000001")])
    unit = plan.claim(RAW_BARS, 1, now_fn().replace(tzinfo=None), owner="t", lease_s=60)[0]
    plan.finish(unit, Result(PARKED, "no_defensible_symbol", "stale"), now_fn().replace(tzinfo=None))
    s.commit()
    still_none = UnitSpec(RAW_BARS, key, src, dict(none, reason="still stale"), security_id="QS000000001")
    assert plan.refresh_decisions([still_none], ("no_defensible_symbol",),
                                  reopen_if=lambda sp: bool(sp.payload.get("symbol"))) == 0
    assert s.get(BackfillUnit, unit.id).state == PARKED
    found = {"symbol": "AAPL", "asof": "2026-12-11", "basis": "openfigi_observation", "reason": ""}
    spec = UnitSpec(RAW_BARS, key, src, found, security_id="QS000000001", group_key="2026-12-11|a|b")
    assert plan.refresh_decisions([spec], ("no_defensible_symbol",),
                                  reopen_if=lambda sp: bool(sp.payload.get("symbol"))) == 1
    u = s.get(BackfillUnit, unit.id)
    assert u.state == PENDING and json.loads(u.payload)["symbol"] == "AAPL" and u.group_key == "2026-12-11|a|b"
    assert s.query(BackfillAttempt).filter_by(unit_id=unit.id, outcome="replanned").count() == 1
    # A parked unit with another outcome (a person decides) is left alone.
    unit.state, unit.last_outcome = PARKED, "fingerprint_mismatch"
    s.flush()
    assert plan.refresh_decisions([UnitSpec(RAW_BARS, key, src, none)], ("no_defensible_symbol",)) == 0
    s.close()
    w.engine.dispose()


# ---------------------------------------------------------------------------
# one rejected symbol in a batch
# ---------------------------------------------------------------------------

def test_a_symbol_the_vendor_rejects_is_dropped_and_the_rest_of_the_batch_is_asked_again():
    fake = FakeAlpaca([Company([("ALPH", None, None)], date(2024, 1, 2), date(2024, 3, 28))])
    fake.queue.append(FakeResponse(400, {"message": "invalid symbol: 9666655D"}))
    provider = AlpacaRawProvider(make_http(fake), feed="sip", now=now_fn)
    out = provider.fetch_raw_many(["ALPH", "9666655D"], "2024-01-02", "2024-03-28", asof="2024-03-28")
    assert out["9666655D"].result.status is FetchStatus.NOT_FOUND
    assert "rejected the symbol" in out["9666655D"].result.detail
    assert out["ALPH"].result.status is FetchStatus.DATA and len(out["ALPH"].result.bars) > 0
    sent = [c["params"]["symbols"] for c in fake.calls if c["path"] == "/v2/stocks/bars"]
    assert sent == ["ALPH,9666655D", "ALPH"]


def test_a_400_that_names_no_symbol_still_fails_the_whole_request():
    fake = FakeAlpaca([Company([("ALPH", None, None)], date(2024, 1, 2), date(2024, 3, 28))])
    fake.queue.append(FakeResponse(400, {"message": "invalid timeframe"}))
    provider = AlpacaRawProvider(make_http(fake), feed="sip", now=now_fn)
    out = provider.fetch_raw_many(["ALPH", "BETA"], "2024-01-02", "2024-03-28", asof="2024-03-28")
    assert {s: f.result.status for s, f in out.items()} == {"ALPH": FetchStatus.ERROR, "BETA": FetchStatus.ERROR}
    assert len([c for c in fake.calls if c["path"] == "/v2/stocks/bars"]) == 1
