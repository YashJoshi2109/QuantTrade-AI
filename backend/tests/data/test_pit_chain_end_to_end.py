"""The whole point-in-time chain in one test, offline: discovery -> security master ->
rename reconciliation -> raw bars -> corporate actions -> total returns -> history status ->
research backtest -> point-in-time sectors and concentration -> 11-gate evaluation.

Every hop uses the real module of the pull request that owns it and asserts what
it hands to the next hop, so the test fails at the seam that broke. The world is
``pit_chain_fixture`` (four invented securities); nothing here is tuned to make a
gate pass, and the verdict it asserts is FAIL.
"""
from __future__ import annotations

from datetime import date, datetime

import pytest

import pit_chain_fixture as fx
from alpaca_fake import make_http, now_fn, weekdays
from app.models.pit_sector import PIT_SECTOR_TABLES
from app.models.security_lifecycle import SECURITY_LIFECYCLE_TABLES, AliasTransition
from app.models.security_master import SECURITY_MASTER_TABLES, RawPriceBar, SecurityReviewFlag
from data.ingestion.alpaca_actions import ingest_corporate_actions
from data.ingestion.alpaca_raw import AlpacaRawIngestion, RawIngestTarget
from data.security_master.adapters import apply_delisting_evidence
from data.security_master.alias_reconcile import AliasReconciler, State
from data.security_master.alpaca_actions import SOURCE as ALPACA_ACTION_SOURCE
from data.security_master.corporate_actions import ActionType, CorporateActionRecord, CorporateActionStore
from data.security_master.identifiers import IdentifierMapping, IdentifierType, ValidationStatus
from data.security_master.raw_prices import RawPriceStore
from data.security_master.registry import ResolutionOutcome, SecurityRegistry
from data.security_master.research_bridge import (TotalReturnBarSource, backtest_history_adapter,
                                                  discovery_mappings)
from data.security_master.returns import compute_total_returns, period_total_return, total_return_frame
from data.security_master.status import (HistoryStatus, StatusEvidence, StatusStore, TerminalReturnBasis,
                                         evidence_from_fetch, universe_as_of)
from data.security_master.sector import SectorReader, SicObservation, SicObservationStore, derive_security_sic
from data.security_master.trading_calendar import TradingCalendar
from ml.governance import adapters as gov
from ml.governance import gates
from ml.pit_dataset.sectors import PointInTimeSectors
from ml.research_backtest import BacktestConfig, ExecutionMode, run_backtest, simulate
from ml.research_eval import portfolio as pf

DIVIDEND_KNOWN = date(2024, 5, 20)        # the dividend record reached us three sessions after the ex-date
SPLIT_OBSERVED = date(2024, 4, 10)        # the split was seen at the vendor before its ex-date
FINAL_PRICE, RECOVERY_VALUE = 5.0, 2.0    # what FAILCO holders could sell at / were later paid, per share
SIGNAL_1, SIGNAL_2 = date(2024, 1, 3), date(2024, 5, 2)


# ── hop 1: discovery (#232) ──────────────────────────────────────────────────

def hop_discovery() -> fx.Discovery:
    d = fx.discovery()
    by_source = {}
    for r in d.mapping_records:
        by_source.setdefault(r.source, []).append(r)
    assert {s: len(rs) for s, rs in by_source.items()} == {"sec_13f_list": 4, "sec_ftd": 5, "openfigi": 4}
    # No internal ID and no lifecycle status leave the discovery layer.
    assert not any(hasattr(r, "security_id") or hasattr(r, "status") for r in d.mapping_records)
    assert [(r.event, r.id_type) for r in d.delisting_records] == [
        ("form_25", "CIK"), ("form_25", "CIK"), ("sec_13f_list_deleted", "CUSIP"), ("sec_13f_list_deleted", "CUSIP")]
    return d


# ── hop 2: stable security IDs (#234) ────────────────────────────────────────

def hop_registry(session, d: fx.Discovery) -> dict:
    reg = SecurityRegistry(session)
    mappings, skipped = discovery_mappings(d.mapping_records)
    assert [(r.source, r.id_value, why) for r, why in skipped] == [
        ("openfigi", fx.FAILCO, "validation_status=unmapped")]
    report = reg.ingest(mappings)
    assert (len(report.created), report.attached, report.deferred, report.conflicts, report.flags_raised) == (
        4, [], [], [], 0)
    ids = {c: dict(report.created)[f"cusip:{c}"] for c in (fx.NORTH, fx.FAILCO, fx.REUSER, fx.GONECO)}
    assert sorted(ids.values()) == ["QS000000001", "QS000000002", "QS000000003", "QS000000004"]

    # Stable: the same delivery again creates nothing and adds no row.
    again = reg.ingest(discovery_mappings(fx.discovery().mapping_records)[0])
    assert (again.created, again.rows_added, again.conflicts) == ([], 0, [])
    assert sorted(sid for _, sid in again.attached) == sorted(ids.values())

    # Nothing in #232-#236 links an issuer CIK to a security, and Form 25 evidence is
    # keyed by CIK. The link is supplied by hand here and named as such.
    for cusip, cik in ((fx.FAILCO, fx.CIK_FAILCO), (fx.GONECO, fx.CIK_GONECO)):
        reg.add_mapping(ids[cusip], IdentifierMapping(
            subject_key=f"cusip:{cusip}", id_type=IdentifierType.CIK, value=cik, known_at=date(2024, 1, 10),
            source="fixture:issuer-cik-link", validation_status=ValidationStatus.VALIDATED))
    return ids


# ── hop 3: rename under one ID, reused ticker under two IDs (#234) ───────────

def hop_resolution(session, ids: dict) -> None:
    reg = SecurityRegistry(session)

    def ticker(symbol, on):
        return reg.resolve(IdentifierType.TICKER, symbol, on)

    assert ticker("OLDN", date(2024, 2, 1)).security_id == ids[fx.NORTH]
    assert ticker("NEWN", date(2024, 4, 1)).security_id == ids[fx.NORTH]            # same ID after the rename
    assert ticker("OLDN", date(2024, 4, 1)).reason_code == "not_valid_on_date"
    assert ticker("NEWN", date(2024, 2, 1)).reason_code == "not_valid_on_date"

    assert ticker("RUSE", date(2024, 2, 1)).security_id == ids[fx.FAILCO]
    assert ticker("RUSE", date(2024, 6, 3)).security_id == ids[fx.REUSER]           # reused: another ID
    between = ticker("RUSE", date(2024, 4, 15))
    assert between.outcome is ResolutionOutcome.UNKNOWN and between.security_id is None
    assert set(between.candidates) == {ids[fx.FAILCO], ids[fx.REUSER]}              # reported, none picked

    # OpenFIGI's "latest ticker" of the dead company is stored but resolves nothing.
    assert ticker("GONE", fx.OPENFIGI_FETCHED.date()).reason_code == "only_unvalidated"
    # Its FIGI is identity resolution only: invisible to a read pinned before the fetch.
    assert reg.resolve("figi", fx.FIGI_NORTH, date(2024, 2, 1)).security_id == ids[fx.NORTH]
    assert reg.resolve("figi", fx.FIGI_NORTH, date(2024, 2, 1),
                       knowledge_date=date(2024, 2, 1)).outcome is ResolutionOutcome.UNKNOWN


# ── hop 4: the rename goes through the reconciliation state machine (#238) ───

def hop_rename_reconciliation(session, ids: dict, fake, provider) -> None:
    north = ids[fx.NORTH]
    ingest = AlpacaRawIngestion(session, provider)
    rec = AliasReconciler(session, provider, now=now_fn)

    # Detected from the registry: one security whose ticker changes with no session in between.
    (found,) = rec.detect_from_registry()
    assert (found.registered, found.old_symbol, found.new_symbol, found.effective_date) == (
        True, "OLDN", "NEWN", fx.RENAME_DAY)
    (transition,) = session.query(AliasTransition).all()
    assert transition.security_id == north and rec.state(transition.id) is State.PENDING
    # The reused ticker is two securities with a gap between them: not a rename, however it is proposed.
    canonical, why = rec.canonical_security("RUSE", "RUSE", fx.REUSE_DAY)
    assert canonical is None and "alias not resolved to one security" in why
    refused = rec.register(ids[fx.FAILCO], "RUSE", "GONE", fx.REUSE_DAY, detected_by="fixture")
    assert (refused.registered, refused.transition_id) == (False, None)
    assert session.query(AliasTransition).count() == 1
    assert rec.detect_from_registry()[0].reason == "already registered"

    # While PENDING: bars before the rename are ordinary; anything reaching it is refused unfetched.
    last_old = date(2024, 2, 29)
    (before,) = ingest.run([RawIngestTarget("OLDN")], fx.FIRST_DAY.isoformat(), last_old.isoformat()).outcomes
    assert (before.state, before.security_id, before.inserted) == ("stored", north, len(weekdays(fx.FIRST_DAY, last_old)))
    n_calls = len(fake.calls)
    (after,) = ingest.run([RawIngestTarget("NEWN")], fx.RENAME_DAY.isoformat(), fx.LAST_DAY.isoformat()).outcomes
    (across,) = ingest.run([RawIngestTarget("NEWN", security_id=north)], "2024-02-01", "2024-03-28").outcomes
    assert (after.state, across.state) == ("blocked_pending_rename", "blocked_pending_rename")
    assert "lies after" in after.detail and "crosses" in across.detail and "state pending" in after.detail
    assert len(fake.calls) == n_calls
    store = RawPriceStore(session)
    assert store.get_bars(north, fx.SOURCE)[-1].bar_date == last_old

    # One attempt: all four checks pass, both aliases are appended under the one security ID.
    out = rec.advance(transition.id)
    assert out.state is State.VERIFIED and [(c.name, c.outcome) for c in out.checks] == [
        ("identity", "pass"), ("calendar", "pass"), ("coverage", "pass"), ("fingerprint", "pass")]
    window_start, window_end = rec.window(fx.RENAME_DAY)
    n_old, n_new = len(weekdays(window_start, last_old)), len(weekdays(fx.RENAME_DAY, window_end))
    assert (n_old, n_new) == (30, 30)
    assert out.appended == {"old_inserted": 0, "old_unchanged": n_old, "old_restated": 0,      # already stored above
                            "new_inserted": n_new, "new_unchanged": 0, "new_restated": 0}
    assert [e.to_state for e in rec.history(transition.id)] == ["pending", "reconciling", "verified"]
    assert [b.bar_date for b in store.get_bars(north, fx.SOURCE)] == weekdays(fx.FIRST_DAY, window_end)
    assert {r.security_id for r in session.query(RawPriceBar).all()} == {north}
    assert all(c["params"]["adjustment"] == "raw" for c in fake.calls)
    assert session.query(SecurityReviewFlag).filter_by(kind="rename_not_reconciled").count() == 1   # the refused proposal
    assert rec.advance(transition.id).changed is False                 # VERIFIED is final


# ── hop 5: raw bars through the Alpaca provider and the bounded ingest (#236) ─

def hop_raw_bars(session, ids: dict, fake, provider) -> None:
    ingest = AlpacaRawIngestion(session, provider)

    def run(symbol, start: date, end: date):
        (outcome,) = ingest.run([RawIngestTarget(symbol)], start.isoformat(), end.isoformat()).outcomes
        return outcome

    expected = [
        ("NEWN", fx.RENAME_DAY, fx.LAST_DAY, fx.NORTH, 30),          # no longer blocked; 30 bars came with the rename
        ("RUSE", fx.FIRST_DAY, fx.FAILCO_LAST_BAR, fx.FAILCO, 0),
        ("RUSE", fx.REUSE_DAY, fx.LAST_DAY, fx.REUSER, 0),
        ("GONE", fx.FIRST_DAY, fx.GONECO_LAST_BAR, fx.GONECO, 0),
    ]
    for symbol, start, end, cusip, already in expected:
        o = run(symbol, start, end)
        assert (o.state, o.security_id) == ("stored", ids[cusip]), (symbol, o.detail)
        assert (o.inserted, o.unchanged, o.restated) == (len(weekdays(start, end)) - already, already, 0), symbol
        assert (o.source_id, o.adjustment, o.asof) == (fx.SOURCE, "raw", end.isoformat())
    assert all(c["params"]["adjustment"] == "raw" for c in fake.calls)

    # One range across both owners of RUSE is refused before any request is sent.
    n_calls = len(fake.calls)
    mixed = run("RUSE", fx.FIRST_DAY, fx.LAST_DAY)
    assert mixed.state == "unresolved_security" and "split the range" in mixed.detail
    assert len(fake.calls) == n_calls

    store = RawPriceStore(session)
    north = store.get_bars(ids[fx.NORTH], fx.SOURCE)
    assert [b.bar_date for b in north] == weekdays(fx.FIRST_DAY, fx.LAST_DAY)       # one series across the rename
    by_date = {b.bar_date: b for b in north}
    assert by_date[fx.SPLIT_EX].close / by_date[date(2024, 4, 12)].close == pytest.approx(0.5, abs=0.001)  # raw
    assert store.get_bars(ids[fx.FAILCO], fx.SOURCE)[-1].bar_date == fx.FAILCO_LAST_BAR
    assert store.get_bars(ids[fx.REUSER], fx.SOURCE)[0].bar_date == fx.REUSE_DAY
    assert {r.source for r in session.query(RawPriceBar).all()} == {fx.SOURCE}


# ── hop 6: corporate actions with known-at dates (#236 adapter, #234 store) ───

def hop_corporate_actions(session, ids: dict, fake) -> None:
    north = ids[fx.NORTH]
    report = ingest_corporate_actions(session, make_http(fake), {"NEWN": north}, "2024-04-01", "2024-06-28",
                                      observed_on=SPLIT_OBSERVED)
    assert (report.status, report.recorded, report.skipped) == ("stored", 1, {})
    store = CorporateActionStore(session)
    store.record(north, CorporateActionRecord(
        action_key="fixture-dividend-1", action_type=ActionType.CASH_DIVIDEND, effective_date=fx.DIVIDEND_EX,
        known_at=DIVIDEND_KNOWN, source="fixture:dividend-record-received-late", cash_amount=fx.DIVIDEND_CASH))

    assert store.known_as_of(north, date(2024, 4, 9)) == []
    (split,) = store.known_as_of(north, SPLIT_OBSERVED)
    assert (split.action_type, split.ratio, split.effective_date, split.known_at, split.source) == (
        ActionType.SPLIT, 2.0, fx.SPLIT_EX, SPLIT_OBSERVED, ALPACA_ACTION_SOURCE)
    assert [a.action_type for a in store.known_as_of(north, date(2024, 5, 19))] == [ActionType.SPLIT]
    assert [a.action_type for a in store.known_as_of(north, DIVIDEND_KNOWN)] == [
        ActionType.SPLIT, ActionType.CASH_DIVIDEND]


# ── hop 7: point-in-time total returns (#234) ────────────────────────────────

def hop_total_returns(session, ids: dict) -> None:
    north = ids[fx.NORTH]
    raw = {b.bar_date: b for b in RawPriceStore(session).get_bars(north, fx.SOURCE)}

    def ret_on(day: date, as_of: date) -> float:
        frame = total_return_frame(session, north, fx.SOURCE, as_of)
        return float(frame.loc[frame["date"] == day, "total_return"].iloc[0])

    # Dividend: ex 05-15, known 05-20. The return of the ex-date bar is the price
    # return until the as-of date reaches the known-at date, and changes on that day only.
    prev, ex = raw[date(2024, 5, 14)].close, raw[fx.DIVIDEND_EX].close
    price_only, with_dividend = ex / prev - 1.0, (ex + fx.DIVIDEND_CASH) / prev - 1.0
    seen = [(d, ret_on(fx.DIVIDEND_EX, d)) for d in weekdays(fx.DIVIDEND_EX, fx.LAST_DAY)]
    assert all(r == pytest.approx(price_only) for d, r in seen if d < DIVIDEND_KNOWN)
    assert all(r == pytest.approx(with_dividend) for d, r in seen if d >= DIVIDEND_KNOWN)
    assert [d for (d, r), (_, before) in zip(seen[1:], seen) if r != before] == [DIVIDEND_KNOWN]

    # Split: known before its ex-date, so from the first day the ex-date bar exists
    # its return carries the ratio. Without the action the same bar reads as -50 %.
    split_aware = 2.0 * raw[fx.SPLIT_EX].close / raw[date(2024, 4, 12)].close - 1.0
    assert abs(split_aware) < 0.01
    assert all(ret_on(fx.SPLIT_EX, d) == pytest.approx(split_aware) for d in weekdays(fx.SPLIT_EX, fx.LAST_DAY))
    unaware = compute_total_returns(list(raw.values()), [])
    assert float(unaware.loc[unaware["date"] == fx.SPLIT_EX, "total_return"].iloc[0]) == pytest.approx(-0.5, abs=0.001)

    # Nothing about another security moved, and the period return is the compounded index.
    reuser = ids[fx.REUSER]
    cols = ["date", "total_return", "tri"]
    assert total_return_frame(session, reuser, fx.SOURCE, date(2024, 5, 17))[cols].equals(
        total_return_frame(session, reuser, fx.SOURCE, fx.LAST_DAY)[cols].iloc[:13])
    whole = period_total_return(session, north, fx.SOURCE, fx.FIRST_DAY, fx.LAST_DAY)
    frame = total_return_frame(session, north, fx.SOURCE, fx.LAST_DAY)
    assert whole.complete and whole.value == pytest.approx(frame["tri"].iloc[-1] - 1.0)
    early = period_total_return(session, north, fx.SOURCE, fx.FIRST_DAY, date(2024, 5, 17))
    assert early.value == pytest.approx(
        total_return_frame(session, north, fx.SOURCE, date(2024, 5, 17))["tri"].iloc[-1] - 1.0)


# ── hop 8: history status and terminal evidence (#232 records, #234 status) ──

def hop_history_status(session, ids: dict, d: fx.Discovery, provider) -> None:
    applied = apply_delisting_evidence(session, d.delisting_records)
    assert applied.unresolved == []
    assert applied.applied == [(ids[fx.FAILCO], "delisted"), (ids[fx.GONECO], "delisted"),
                               (ids[fx.FAILCO], "missing_data"), (ids[fx.GONECO], "missing_data")]
    store = StatusStore(session)
    # What FAILCO holders received is in no source of #232-#236; recorded by hand, with a source.
    gone = fx.FAILCO_LAST_BAR
    store.record(ids[fx.FAILCO], StatusEvidence(
        HistoryStatus.DELISTED, "fixture:liquidation-plan", date(2024, 4, 20), effective_date=gone,
        terminal_basis=TerminalReturnBasis.SHAREHOLDER_RECOVERY_VALUE, terminal_value_per_share=RECOVERY_VALUE))
    store.record(ids[fx.FAILCO], StatusEvidence(
        HistoryStatus.DELISTED, "fixture:otc-last-trade", date(2024, 4, 5), effective_date=gone,
        terminal_basis=TerminalReturnBasis.FINAL_TRADING_PRICE, terminal_value_per_share=FINAL_PRICE))
    # NORTH is active on the evidence of a real fetch outcome; REUSER gets no evidence at all.
    fetch = provider.fetch_raw("NEWN", "2024-06-03", fx.LAST_DAY.isoformat(), asof=fx.LAST_DAY.isoformat())
    store.record(ids[fx.NORTH], evidence_from_fetch(fetch.result, fx.LAST_DAY))

    def status(cusip, on=fx.LAST_DAY):
        return store.status_as_of(ids[cusip], on, price_source=fx.SOURCE)

    failco = status(fx.FAILCO)
    last_close = RawPriceStore(session).get_bars(ids[fx.FAILCO], fx.SOURCE)[-1].close
    assert (failco.status, failco.confirmed_failure) == (HistoryStatus.DELISTED, False)   # a Form 25 is not a failure
    first_evidence = store.history(ids[fx.FAILCO], fx.LAST_DAY)[0]
    assert (first_evidence.evidence_source, first_evidence.evidence_date) == (
        f"edgar_form_index:form_25:{fx.CIK_FAILCO}-24-000001", date(2024, 3, 30))
    assert failco.terminal.basis is TerminalReturnBasis.FINAL_TRADING_PRICE               # outranks recovery value
    assert failco.terminal.value == pytest.approx(FINAL_PRICE / last_close - 1.0)
    assert status(fx.FAILCO, date(2024, 3, 29)).unresolved             # the filing is public the day after

    goneco = status(fx.GONECO)
    assert goneco.status is HistoryStatus.DELISTED
    assert (goneco.terminal.basis, goneco.terminal.value) == (TerminalReturnBasis.UNAVAILABLE, None)
    over = period_total_return(session, ids[fx.GONECO], fx.SOURCE, fx.FIRST_DAY, fx.LAST_DAY)
    assert (over.value, over.complete) == (None, False) and "terminal return unavailable" in over.reason

    assert status(fx.NORTH).status is HistoryStatus.ACTIVE
    assert status(fx.REUSER).status is HistoryStatus.UNRESOLVED


# ── hop 9: research backtest by security ID (#233) ───────────────────────────

def hop_backtest(session, ids: dict):
    north, failco, reuser, goneco = (ids[c] for c in (fx.NORTH, fx.FAILCO, fx.REUSER, fx.GONECO))
    bars = TotalReturnBarSource(session, fx.SOURCE, fx.LAST_DAY)
    calendar = bars.calendar(ids.values())
    history = backtest_history_adapter(session, fx.LAST_DAY, fx.SOURCE)
    signals = {SIGNAL_1: {north: 0.3, failco: 0.3, goneco: 0.3}, SIGNAL_2: {north: 0.4, reuser: 0.4}}

    sim = simulate(signals=signals, bars=bars, calendar=calendar, execution_mode=ExecutionMode.NEXT_CLOSE,
                   cost_bps_per_side=10.0, status_provider=history, evidence_provider=history, failure_loss=-1.0)

    # Next-session-close execution, by security ID, on total-return-consistent prices.
    first = [f for f in sim.fills if f.signal_session == SIGNAL_1]
    assert {f.security_id for f in first} == {north, failco, goneco}
    for f in first:
        assert f.fill_session == calendar.next_session(SIGNAL_1) == date(2024, 1, 4)
        assert f.price == bars.bar(f.security_id, f.fill_session).close
        assert f.cost == pytest.approx(abs(f.notional) * 10.0 / 1e4)
    assert {f.fill_session for f in sim.fills if f.signal_session == SIGNAL_2} == {date(2024, 5, 3)}

    # Terminal returns: evidence in priority order for FAILCO, nothing for GONECO.
    events = {e.security_id: e for e in sim.terminal_events}
    assert set(events) == {failco, goneco}
    last_close = RawPriceStore(session).get_bars(failco, fx.SOURCE)[-1].close
    f = events[failco]
    # 2024-03-29 is Good Friday: the first session after FAILCO's last bar is the Monday.
    assert (f.session, f.status, f.basis, f.treatment) == (date(2024, 4, 1), "delisted", "final_trading_price",
                                                           "evidence")
    assert f.terminal_return == pytest.approx(FINAL_PRICE / last_close - 1.0)
    assert (f.estimated, f.confirmed_failure, f.evidence_source) == (False, False, "fixture:otc-last-trade")
    g = events[goneco]
    assert (g.session, g.status, g.basis, g.treatment) == (date(2024, 5, 1), "delisted", "unavailable",
                                                           "held_at_last_mark")
    assert (g.terminal_return, g.estimated, g.confirmed_failure) == (None, True, False)
    # The held position cannot be sold on a later rebalance and is still on the book at the end.
    assert [(n.security_id, n.reason) for n in sim.no_fills] == [(goneco, "no_bar")]
    assert set(sim.held_at_last_mark_value_end) == {goneco}

    report = run_backtest(signals=signals, bars=bars, calendar=calendar, status_provider=history,
                          evidence_provider=history)
    payload = report.gate_payload()
    assert payload["estimated"] is True and payload["base"]["estimated"] is True
    assert payload["estimated_reasons"] == ["unconfirmed_or_unresolved_held_at_last_mark"]
    assert payload["failure_loss_sensitivity"] == []            # no confirmed failure: no assumed loss was used
    assert (payload["base"]["execution_mode"], payload["base"]["cost_bps_per_side"]) == ("next_close", 10.0)
    assert [r["cost_bps_per_side"] for r in payload["cost_sensitivity"]] == [10.0, 5.0, 25.0, 50.0]
    assert [r["execution_mode"] for r in payload["execution_comparison"]] == ["next_close", "next_open"]
    exposure = payload["exposure"]
    assert (exposure["n_held_at_last_mark"], exposure["n_estimated_failure"]) == (1, 0)
    assert set(exposure["by_basis"]) == {"final_trading_price", "unavailable"}
    assert payload["base"]["net_total_return"] == pytest.approx(sim.nav[-1] - 1.0)
    return signals, payload


# ── hop 10: point-in-time sectors and concentration ──────────────────────────

CIK_NORTH = "9990000001"
SECTOR_FILED = date(2023, 11, 1)


def hop_sectors(session, ids: dict, signals: dict) -> dict:
    north, failco, reuser, goneco = (ids[c] for c in (fx.NORTH, fx.FAILCO, fx.REUSER, fx.GONECO))
    # NORTH's CIK link, supplied by hand like FAILCO's and GONECO's in hop 2, but known before the
    # first signal. FAILCO's and GONECO's links are known from 2024-01-10: after SIGNAL_1.
    SecurityRegistry(session).add_mapping(north, IdentifierMapping(
        subject_key=f"cusip:{fx.NORTH}", id_type=IdentifierType.CIK, value=CIK_NORTH, known_at=date(2023, 12, 1),
        source="fixture:issuer-cik-link", validation_status=ValidationStatus.VALIDATED))
    store = SicObservationStore(session)
    for cik, sic, accession in ((CIK_NORTH, "3674", "9990000001-23-000007"),
                                (fx.CIK_FAILCO, "2834", "9990000002-23-000007"),
                                (fx.CIK_GONECO, "7372", "9990000004-23-000007")):
        assert store.record(SicObservation(cik=cik, accession=accession, form="10-K", sic=sic, filed=SECTOR_FILED,
                                           accepted_et=datetime(2023, 11, 1, 16, 10)))
    report = derive_security_sic(session)
    assert (report.recorded, report.unlinked) == (3, [])

    sectors = PointInTimeSectors(SectorReader(session, knowledge_date=fx.LAST_DAY), TradingCalendar())
    first = sectors.assign(signals[SIGNAL_1], SIGNAL_1)
    assert first[north].sector == "information_technology"
    # The issuer filed with its SIC in November, but the link to the security was learned on
    # 2024-01-10: on 2024-01-03 the sector is not yet known. Never back-filled.
    assert (first[failco].reason, first[goneco].reason) == ("no_sic_history", "no_sic_history")
    assert sectors.assign([failco], date(2024, 1, 10))[failco].sector == "health_care"
    assert sectors.assign([reuser], SIGNAL_2)[reuser].reason == "no_sic_history"     # no CIK link at all
    return sectors


def hop_concentration(session, ids: dict, signals: dict, sectors) -> dict:
    bars = TotalReturnBarSource(session, fx.SOURCE, fx.LAST_DAY)
    engine = pf.EngineInputs(bars, bars.calendar(ids.values()), backtest_history_adapter(session, fx.LAST_DAY,
                                                                                         fx.SOURCE),
                             BacktestConfig())
    conc = pf.concentration(signals, engine, sectors=sectors)
    sec = conc["sector"]
    assert sec["status"] == "evaluated" and conc["attribution_residual"] == pytest.approx(0.0, abs=1e-9)
    assert conc["max_contribution_sector"] == "information_technology"            # NORTH, the only known one
    assert {u["security_id"]: u["reason"] for u in sec["unknown_securities"]} == {
        ids[fx.FAILCO]: "no_sic_history", ids[fx.GONECO]: "no_sic_history", ids[fx.REUSER]: "no_sic_history"}
    positive = sum(u["share"] for u in sec["unknown_securities"] if u["share"] > 0)
    assert conc["max_sector_return_contribution"] == pytest.approx(
        max(0.0, sec["max_known_sector_return_contribution"]) + positive)
    return conc


# ── hop 11: the 11 gates (#235) ───────────────────────────────────────────────

def hop_gates(session, signals: dict, payload: dict, conc: dict) -> dict:
    snapshots = [universe_as_of(session, t, status_as_of=fx.LAST_DAY, price_source=fx.SOURCE) for t in sorted(signals)]
    assert [s.status_counts for s in snapshots] == [
        {"active": 1, "missing_data": 0, "delisted": 2, "acquired_merged": 0, "bankrupt": 0, "unresolved": 0},
        {"active": 1, "missing_data": 0, "delisted": 0, "acquired_merged": 0, "bankrupt": 0, "unresolved": 1},
    ]
    bundle = gov.merge(
        gov.universe_from_snapshots(snapshots, targets_by_date=signals, source="security_master:universe_as_of"),
        gov.from_backtest_gate_payload(payload),
        gov.benchmark_strategy_side(payload),
        {"concentration": conc},
    )
    report = gates.evaluate(bundle, now=datetime(2026, 12, 3))
    return report


EXPECTED_GATES = {
    # Nothing in this chain trains or scores a model, so the model gates have no input.
    "G01_walk_forward_validation": ("not_evaluated", "missing input section 'walk_forward'"),
    "G02_leakage_prevention": ("not_evaluated", "missing input section 'leakage'"),
    # Every targeted security was a universe member on its signal date; 2 of the 4 members are delisted.
    "G03_survivorship_bias_control": ("pass", "rule holds"),
    "G04_directional_accuracy": ("not_evaluated", "missing input section 'metrics'"),
    "G05_information_coefficient": ("not_evaluated", "missing input section 'metrics'"),
    "G06_ic_consistency": ("not_evaluated", "missing input section 'metrics'"),
    # The fixture strategy loses money net of costs (30 % of the book was in FAILCO).
    "G07_cost_adjusted_performance": ("fail", None),
    # The backtest payload has the strategy's figures and no benchmark's.
    "G08_benchmark_comparison": ("not_evaluated", "missing input 'benchmark_cumulative_return'"),
    # Evaluated from the engine's attribution and the point-in-time sectors. Two rebalances on
    # four names cannot meet the limits; FAILCO, of unknown sector on its signal date, counts at
    # its worst case.
    "G09_concentration_limits": ("fail", "max_symbol_frequency 1.0000 > 0.4; max_symbol_return_contribution "
                                         "1.2522 > 0.2; max_sector_return_contribution 1.2522 > 0.35"),
    "G10_regime_robustness": ("not_evaluated", "missing input section 'regimes'"),
    "G11_robustness_reruns": ("not_evaluated", "missing input section 'robustness'"),
}


@pytest.fixture
def chain_session():
    """In-memory SQLite with the security-master and the rename-lifecycle tables (neither is created at app startup)."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from app.db.database import Base

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine, tables=[m.__table__ for m in SECURITY_MASTER_TABLES + SECURITY_LIFECYCLE_TABLES
                                             + PIT_SECTOR_TABLES])
    session = sessionmaker(bind=engine)()
    yield session
    session.close()
    engine.dispose()


def test_point_in_time_chain_end_to_end(chain_session):
    sm_session = chain_session
    discovery = hop_discovery()
    ids = hop_registry(sm_session, discovery)
    hop_resolution(sm_session, ids)
    fake = fx.alpaca_world()
    provider = fx.raw_provider(fake)
    hop_rename_reconciliation(sm_session, ids, fake, provider)
    hop_raw_bars(sm_session, ids, fake, provider)
    hop_corporate_actions(sm_session, ids, fake)
    hop_total_returns(sm_session, ids)
    hop_history_status(sm_session, ids, discovery, provider)
    signals, payload = hop_backtest(sm_session, ids)
    sectors = hop_sectors(sm_session, ids, signals)
    conc = hop_concentration(sm_session, ids, signals, sectors)
    report = hop_gates(sm_session, signals, payload, conc)

    got = {g["id"]: (g["status"], g["reason"]) for g in report["gates"]}
    assert set(got) == set(EXPECTED_GATES)
    for gate_id, (status, reason) in EXPECTED_GATES.items():
        assert got[gate_id][0] == status, (gate_id, got[gate_id])
        if reason is not None:
            assert got[gate_id][1] == reason, gate_id

    g03, g07 = (next(g for g in report["gates"] if g["id"].startswith(p)) for p in ("G03", "G07"))
    assert g03["evidence"] == {"point_in_time": True, "n_securities": 4, "n_delisted": 2,
                               "source": "security_master:universe_as_of"}
    assert g03["estimated"] is True                 # one member's history is unresolved
    assert payload["base"]["net_total_return"] < 0 and payload["base"]["net_sharpe"] < 0
    assert g07["reason"].startswith("net cumulative return ") and "; net Sharpe " in g07["reason"]
    assert g07["evidence"]["execution"] == "next_close" and set(g07["evidence"]["sensitivity"]) == {"5", "25", "50"}
    assert g07["estimated"] is True                 # the backtest's estimated flag reached the gate

    assert (report["verdict"], report["gates_passed"], report["gates_failed"], report["gates_not_evaluated"]) == (
        "FAIL", 1, 2, 8)
    assert report["estimated_data"] is True
    assert report["estimated_sections"] == ["benchmark", "cost", "universe"]
    assert report["estimated_fields"] == ["history_status:unresolved", "unconfirmed_or_unresolved_held_at_last_mark"]
    # The gate config is a proposal: evaluation works, nothing evaluated under it can be promoted.
    assert report["config_approved"] is False
    assert gates.verify_report(report)[0] is False
