"""Terminal value evidence: dated records from sources, fed to the unchanged priority order;
an unknown outcome stays unavailable. Prices and issuers are invented."""
from __future__ import annotations

from datetime import date, timedelta

import pytest

from app.models.pit_evidence import TerminalEvidenceRow
from data.providers.identifiers.sec_form25 import parse_form25_submission
from data.security_master.corporate_actions import ActionType, CorporateActionRecord
from data.security_master.status import (TERMINAL_BASIS_PRIORITY, HistoryStatus, StatusEvidence, StatusStore,
                                         TerminalReturnBasis)
from data.security_master.terminal_evidence import (BANKRUPTCY_OUTCOME_SOURCES, FinalPricePolicy, TerminalApplyPolicy,
                                                    TerminalEvidence, TerminalEvidenceStore, Verification,
                                                    apply_terminal_evidence, corroborate, derive_final_trading_price,
                                                    terminal_evidence_from_form25,
                                                    terminal_evidence_from_merger_actions)
from evidence_fakes import (CIK_ONE, PRICE_SOURCE, add_bars, ev_session, form25_nse, make_security,  # noqa: F401
                            nyse_style_notice)

LAST_BAR = date(2024, 3, 22)
FORM25_KNOWN = date(2024, 3, 15)      # the fixture notices are accepted 09:15 ET on the filing date
CASH_SENTENCE = ("The merger between Example Holdings Limited and Sample Merger Sub Ltd. became effective before "
                 "market open on March 14, 2024. Each Common Share of Example Holdings Limited was exchanged for "
                 "USD 50.00 in cash.")


def bars_until(session, sid, last=LAST_BAR, close=49.5, n=10):
    add_bars(session, sid, [(last - timedelta(days=i), close) for i in range(n)][::-1])


def delisted(session, sid, *, failure=False, source="edgar_form25_body:25-NSE:9990000901-24-000001",
             status=HistoryStatus.DELISTED):
    StatusStore(session).record(sid, StatusEvidence(status, source, FORM25_KNOWN, effective_date=date(2024, 3, 25),
                                                    failure_confirmed=failure))


@pytest.fixture
def ended(ev_session):
    sid = make_security(ev_session, "99000710", "ENDD", date(2023, 1, 3))
    bars_until(ev_session, sid)
    return ev_session, sid


def terminal(session, sid, on):
    return StatusStore(session).status_as_of(sid, on, price_source=PRICE_SOURCE).terminal


# ---------------------------------------------------------------------------
# The order and the unavailable outcome are unchanged
# ---------------------------------------------------------------------------

def test_the_priority_order_is_unchanged_and_unavailable_is_not_evidence(ended):
    s, sid = ended
    assert [b.value for b in TERMINAL_BASIS_PRIORITY] == [
        "verified_delisting_return", "final_trading_price", "shareholder_recovery_value", "unavailable"]
    with pytest.raises(ValueError, match="unavailable outcome is not evidence"):
        TerminalEvidence(sid, "x", TerminalReturnBasis.UNAVAILABLE, HistoryStatus.DELISTED, Verification.MANUAL,
                         date(2024, 4, 1))
    with pytest.raises(ValueError, match="needs a terminal status"):
        TerminalEvidence(sid, "x", TerminalReturnBasis.FINAL_TRADING_PRICE, HistoryStatus.ACTIVE,
                         Verification.MANUAL, date(2024, 4, 1), value_per_share=1.0)
    with pytest.raises(ValueError, match="manual or corroborated"):
        TerminalEvidence(sid, "x", TerminalReturnBasis.VERIFIED_DELISTING_RETURN, HistoryStatus.DELISTED,
                         Verification.VENDOR_STATED, date(2024, 4, 1), stated_return=-0.3)


def test_an_unknown_outcome_stays_unavailable(ended):
    s, sid = ended
    delisted(s, sid)
    # every record held for a reason: not accepted, implausible, contradicting a bankrupt status
    held = [
        TerminalEvidence(sid, "vendor:x", TerminalReturnBasis.SHAREHOLDER_RECOVERY_VALUE, HistoryStatus.ACQUIRED_MERGED,
                         Verification.VENDOR_STATED, date(2024, 4, 2), value_per_share=495.0, reference="r1"),
    ]
    rep = apply_terminal_evidence(s, held, price_source=PRICE_SOURCE)
    assert rep.applied == [] and "another share basis" in rep.held[0][1]
    rep = apply_terminal_evidence(s, [TerminalEvidence(
        sid, "vendor:y", TerminalReturnBasis.SHAREHOLDER_RECOVERY_VALUE, HistoryStatus.ACQUIRED_MERGED,
        Verification.VENDOR_STATED, date(2024, 4, 3), value_per_share=50.0, reference="r2")],
        price_source=PRICE_SOURCE, policy=TerminalApplyPolicy(accept=frozenset({Verification.MANUAL})))
    assert rep.applied == [] and "not accepted" in rep.held[0][1]
    t = terminal(s, sid, date(2024, 12, 31))
    assert t.basis is TerminalReturnBasis.UNAVAILABLE and t.value is None and not t.available
    assert s.query(TerminalEvidenceRow).count() == 2          # stored, not applied


def test_bankruptcy_recovery_has_no_free_source_and_stays_unavailable(ended):
    s, sid = ended
    delisted(s, sid, status=HistoryStatus.BANKRUPT, source="edgar_submissions:8-K:1.03")
    assert {name for name, _ in BANKRUPTCY_OUTCOME_SOURCES} >= {"SEC 8-K item 1.03", "court dockets (PACER)"}
    merger = TerminalEvidence(sid, "alpaca:corporate_actions", TerminalReturnBasis.SHAREHOLDER_RECOVERY_VALUE,
                              HistoryStatus.ACQUIRED_MERGED, Verification.VENDOR_STATED, date(2024, 4, 2),
                              value_per_share=50.0, reference="a1")
    rep = apply_terminal_evidence(s, [merger], price_source=PRICE_SOURCE)
    assert rep.applied == [] and "a person decides" in rep.held[0][1]
    ev, why = derive_final_trading_price(s, sid, PRICE_SOURCE, date(2024, 6, 1))
    assert ev is None and "confirmed failure" in why
    st = StatusStore(s).status_as_of(sid, date(2024, 12, 31), price_source=PRICE_SOURCE)
    assert st.status is HistoryStatus.BANKRUPT and st.terminal.basis is TerminalReturnBasis.UNAVAILABLE


# ---------------------------------------------------------------------------
# 1. Final trading price derived from the raw store
# ---------------------------------------------------------------------------

def test_the_derived_final_price_needs_independent_terminal_evidence_and_quiet_bars(ended):
    s, sid = ended
    ev, why = derive_final_trading_price(s, sid, PRICE_SOURCE, date(2024, 6, 1))
    assert ev is None and "unresolved" in why
    delisted(s, sid)
    ev, why = derive_final_trading_price(s, sid, PRICE_SOURCE, date(2024, 3, 26))
    assert ev is None and "not yet 5 days old" in why
    ev, why = derive_final_trading_price(s, sid, PRICE_SOURCE, date(2024, 4, 1))
    assert ev.verification is Verification.DERIVED and ev.value_per_share == 49.5
    assert ev.known_at == LAST_BAR + timedelta(days=5) and ev.effective_date == LAST_BAR
    assert ev.source.startswith("derived:raw_store_last_bar")
    assert derive_final_trading_price(s, sid, PRICE_SOURCE, date(2024, 4, 1),
                                      FinalPricePolicy(enabled=False))[0] is None

    rep = apply_terminal_evidence(s, [ev], price_source=PRICE_SOURCE)
    assert rep.applied == [ev]
    t = terminal(s, sid, date(2024, 4, 1))
    assert t.basis is TerminalReturnBasis.FINAL_TRADING_PRICE and t.value == 0.0
    assert terminal(s, sid, date(2024, 3, 26)).basis is TerminalReturnBasis.UNAVAILABLE      # point in time
    st = StatusStore(s).status_as_of(sid, date(2024, 4, 1))
    assert st.effective_date == date(2024, 3, 25)                    # the established date is kept
    assert apply_terminal_evidence(s, [ev], price_source=PRICE_SOURCE).unchanged == 1


def test_a_terminal_status_that_rests_on_a_derivation_alone_gets_no_derived_price(ended):
    s, sid = ended
    delisted(s, sid, source="terminal:derived:derived:raw_store_last_bar:fixture:raw:x")
    ev, why = derive_final_trading_price(s, sid, PRICE_SOURCE, date(2024, 4, 1))
    assert ev is None and "no independent evidence" in why


def test_the_derivation_is_switchable_and_spares_confirmed_failures(ended):
    s, sid = ended
    delisted(s, sid, failure=True)
    assert derive_final_trading_price(s, sid, PRICE_SOURCE, date(2024, 4, 1))[0] is None
    ev, _ = derive_final_trading_price(s, sid, PRICE_SOURCE, date(2024, 4, 1),
                                       FinalPricePolicy(include_confirmed_failures=True))
    rep = apply_terminal_evidence(s, [ev], price_source=PRICE_SOURCE,
                                  policy=TerminalApplyPolicy(apply_derived_final_price=False))
    assert rep.applied == [] and "switched off" in rep.held[0][1]
    assert terminal(s, sid, date(2024, 12, 31)).basis is TerminalReturnBasis.UNAVAILABLE


# ---------------------------------------------------------------------------
# 2. Cash terms of a Form 25-NSE, 3. vendor merger actions, corroboration
# ---------------------------------------------------------------------------

def a3_notice(terms=CASH_SENTENCE, class_text="Common Share"):
    return parse_form25_submission(form25_nse(
        accession="9990000901-24-000011", filed="2024-03-15", cik=CIK_ONE, name="EXAMPLE HOLDINGS LIMITED",
        class_text=class_text, provision="(a)(3)", notice=nyse_style_notice(
            removal="March 25, 2024", provision="(a)(3)", terms=terms,
            sentence="the instruments representing the securities comprising the entire class of this security came "
                     "to evidence, by operation of law or otherwise, other securities in substitution therefor")))


def test_cash_terms_in_the_exchange_notice_become_a_recovery_value_and_outrank_nothing(ended):
    s, sid = ended
    delisted(s, sid)
    n = a3_notice()
    ev, why = terminal_evidence_from_form25(n, sid, link_known_at=date(2024, 1, 5))
    assert why == "parsed" and ev.value_per_share == 50.0 and ev.known_at == FORM25_KNOWN
    assert ev.status is HistoryStatus.ACQUIRED_MERGED and ev.verification is Verification.OFFICIAL_TEXT
    assert terminal_evidence_from_form25(a3_notice(terms="Holders received shares of the acquirer."), sid,
                                         date(2024, 1, 5))[0] is None
    assert terminal_evidence_from_form25(a3_notice(class_text="Common Share; Warrants"), sid, date(2024, 1, 5))[0] is None

    derived, _ = derive_final_trading_price(s, sid, PRICE_SOURCE, date(2024, 4, 1))
    rep = apply_terminal_evidence(s, [derived, ev], price_source=PRICE_SOURCE)
    assert rep.applied == [ev] and "yields" in rep.held[0][1]          # the derived 0 does not displace it
    st = StatusStore(s).status_as_of(sid, date(2024, 4, 1), price_source=PRICE_SOURCE)
    assert st.status is HistoryStatus.ACQUIRED_MERGED
    assert st.terminal.basis is TerminalReturnBasis.SHAREHOLDER_RECOVERY_VALUE
    assert st.terminal.value == pytest.approx(50.0 / 49.5 - 1)
    assert TerminalEvidenceStore(s).known_as_of(sid, date(2024, 3, 14)) == []


def test_vendor_merger_actions_become_recovery_values_only_when_they_can_be_valued(ended):
    s, sid = ended
    acquirer = make_security(s, "99000720", "ACQR", date(2023, 1, 3))
    add_bars(s, acquirer, [(date(2024, 3, 25), 40.0)])
    cash = CorporateActionRecord("m1", ActionType.MERGER, date(2024, 3, 25), date(2024, 3, 26),
                                 "alpaca:corporate_actions:cash_mergers", cash_amount=50.0)
    stock = CorporateActionRecord("m2", ActionType.MERGER, date(2024, 3, 25), date(2024, 3, 20),
                                  "alpaca:corporate_actions:stock_and_cash_mergers", ratio=0.5, cash_amount=30.0,
                                  counterparty_security_id=acquirer)
    unpriced = CorporateActionRecord("m3", ActionType.MERGER, date(2024, 3, 27), date(2024, 3, 27),
                                     "alpaca:corporate_actions:stock_mergers", ratio=0.5, new_symbol="NOPE")
    split = CorporateActionRecord("s1", ActionType.SPLIT, date(2024, 3, 1), date(2024, 3, 1), "x", ratio=2.0)
    out, skipped = terminal_evidence_from_merger_actions(s, sid, [cash, stock, unpriced, split],
                                                         price_source=PRICE_SOURCE)
    by_key = {e.reference: e for e in out}
    assert by_key["m1"].value_per_share == 50.0 and by_key["m1"].known_at == date(2024, 3, 26)
    assert by_key["m2"].value_per_share == pytest.approx(30.0 + 0.5 * 40.0)
    assert by_key["m2"].known_at == date(2024, 3, 25)       # never before the price it uses
    assert [a.action_key for a, _ in skipped] == ["m3"]

    corr = corroborate([by_key["m1"], *terminal_evidence_from_form25(a3_notice(), sid, date(2024, 1, 5))[:1]])
    assert len(corr) == 1 and corr[0].verification is Verification.CORROBORATED
    assert corr[0].known_at == date(2024, 3, 26)
    assert corroborate([by_key["m1"], by_key["m2"]]) == []      # one source family does not corroborate itself
