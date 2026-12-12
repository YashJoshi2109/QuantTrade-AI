"""CIK -> security links and Form 25 bodies: an issuer-level event reaches one security only
when the link is unambiguous. Issuers, CIKs, CUSIPs and dates are invented; two short
excerpts of real exchange wording are pinned with the names changed."""
from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from app.models.security_master import SecurityStatusEvidence
from data.providers.identifiers.sec_form25 import (PROVISIONS, classify_provision, parse_cash_terms,
                                                   parse_form25_submission)
from data.providers.identifiers.sec_issuer_facts import (parse_company_tickers_exchange, parse_cover_page_instance,
                                                         parse_submission_events)
from data.providers.identifiers.security_class import EQUITY, classes_named
from data.security_master.cik_link import (CikLink, CikLinkStore, LinkConfidence, apply_form25_notices, decide_link,
                                           propose_from_cover_pages, propose_from_current_tickers,
                                           record_manual_link)
from data.security_master.status import HistoryStatus, StatusStore
from data.security_master.ticker_intervals import TickerObservation, apply_ticker_intervals, build_ticker_intervals
from evidence_fakes import (CIK_ONE, CIK_TWO, NASDAQ_CIK, NYSE_CIK, cover_instance, company_tickers_exchange, ev_session,  # noqa: F401
                            form25_issuer, form25_nse, make_security, nyse_style_notice, submissions_json)

FILED_10K = "2023-11-01"
AS_OF = date(2024, 12, 31)

# Real exchange wording, names changed (an NYSE 25-NSE of March 2024 and an NYSE American 25-NSE/A).
REAL_CASH_SENTENCE = ("The merger between Example Holdings Limited and Sample Merger Sub Ltd. became effective before "
                      "market open on March 14, 2024. Each Common Share of Example Holdings Limited was exchanged "
                      "for USD 50.00 in cash.")
REAL_WITHDRAWAL = ("The Exchange is now filing this Form 25/A to notify the Commission that the Original Form 25 was "
                   "filed in error. The Company has an ongoing appeal with respect to the delisting of the Securities "
                   "and the Securites remain listed on the Exchange pending completion of that appeal process.")


def notice_b(accession="9990000901-24-000001", cik=CIK_ONE, class_text="Common Stock", filed="2024-03-15",
             removal="March 25, 2024", provision="(b)", form="25-NSE", terms="", exchange=None):
    kw = {"exchange": exchange} if exchange else {}
    return parse_form25_submission(form25_nse(
        accession=accession, filed=filed, cik=cik, name="FIXTURE WIDGETS INC", class_text=class_text,
        provision=provision, form=form, notice=nyse_style_notice(
            removal=removal, provision=provision, sentence="the Exchange has complied with its rules", terms=terms),
        **kw))


def link_by_cover(session, cik, classes, filed=FILED_10K):
    rows = parse_cover_page_instance(cover_instance(cik, "FIXTURE", classes), accession=f"acc-{cik}-{filed}",
                                     filed=filed)
    return propose_from_cover_pages(session, rows)


@pytest.fixture
def widgets(ev_session):
    """CIK_ONE: one common stock (FWID) and notes with no ticker."""
    sid = make_security(ev_session, "99000510", "FWID", date(2023, 1, 3))
    rep = link_by_cover(ev_session, CIK_ONE, [("Common Stock, $0.001 par value", "FWID", "NYSE"),
                                              ("4.250% Notes due 2024", "", "NYSE")])
    assert [link.security_id for link in rep.recorded] == [sid]
    assert len(rep.not_linked) == 1 and "no ticker" in rep.not_linked[0][1]
    return ev_session, sid


# ---------------------------------------------------------------------------
# Parsing what SEC publishes
# ---------------------------------------------------------------------------

def test_form25_nse_body_gives_exchange_class_provision_and_dates():
    n = notice_b()
    assert (n.form, n.issuer_cik, n.exchange_name) == ("25-NSE", CIK_ONE, "FIXTURE STOCK EXCHANGE LLC")
    assert n.class_text == "Common Stock" and n.classes == ("Common Stock",) and n.structured
    assert n.provision is PROVISIONS["b"] and n.provision_source == "xml"
    assert n.provision.initiated_by == "exchange" and n.provision.voluntary is False
    # accepted 09:15 ET on the filing date, before the open: known that day (sec_form25.form25_known_at)
    assert n.removal_date == pd.Timestamp("2024-03-25") and n.knowable_at == pd.Timestamp("2024-03-15")
    assert n.problems == ()


def test_provisions_say_who_initiated_and_none_is_a_failure():
    assert classify_provision("17 CFR 240.12d2-2(c)").voluntary is True
    assert classify_provision("17 CFR 240.12d2-2 (a)(3)").code == "a3"
    assert classify_provision("12d2-2(a)(3)").initiated_by == "operation_of_terms"
    assert classify_provision("Rule 10b-5") is None
    assert all("failure" not in p.evidence_of or "not" in p.evidence_of for p in PROVISIONS.values())


def test_issuer_filed_form25_reads_the_checked_box_and_refuses_to_split_wrapped_lines():
    one = parse_form25_submission(form25_issuer(accession="a-1", filed="2024-03-15", cik=CIK_ONE,
                                                name="FIXTURE WIDGETS INC", class_lines=["Common Shares, no par value"]))
    assert one.provision is PROVISIONS["c"] and one.provision_source == "html_checkbox"
    assert one.classes == ("Common Shares, no par value",) and not one.structured
    wrapped = parse_form25_submission(form25_issuer(accession="a-2", filed="2024-03-15", cik=CIK_ONE,
                                                    name="FIXTURE WIDGETS INC", checked=None,
                                                    class_lines=["Common Stock, par value $0.01", "and Warrants"]))
    assert wrapped.classes == () and "class_list_not_delimited" in wrapped.problems
    assert wrapped.provision is None and "missing_provision" in wrapped.problems
    with pytest.raises(ValueError, match="not a Form 25"):
        parse_form25_submission(b"<SEC-HEADER>\nCONFORMED SUBMISSION TYPE:\t10-K\n</SEC-HEADER>")


def test_issuer_form25_checkbox_is_read_when_the_rule_number_sits_in_its_own_tag():
    # Real layout: the glyph in one table cell, "Pursuant to 17 CFR <FONT>240.12d2-2(c),</FONT>" in the next.
    raw = form25_issuer(accession="a-3", filed="2024-03-15", cik=CIK_ONE, name="FIXTURE WIDGETS INC",
                        class_lines=["Common Stock, $0.01 par value"]).decode("latin-1")
    raw = raw.replace("<P>Pursuant to 17 CFR 240.12d2-2(c),",
                      '<P>Pursuant to 17 CFR <FONT STYLE="white-space:nowrap">240.12d2-2(c),</FONT>')
    n = parse_form25_submission(raw.encode("latin-1"))
    assert n.provision is PROVISIONS["c"] and n.provision_source == "html_checkbox"
    assert "missing_provision" not in n.problems


def test_cash_terms_are_read_only_when_unambiguous():
    assert parse_cash_terms(REAL_CASH_SENTENCE).cash_per_share == 50.0
    assert parse_cash_terms("Each share of X Common Stock was converted into the right to receive USD 1,048.25 "
                            "in cash, without interest.").cash_per_share == 1048.25
    assert parse_cash_terms("Each share of X was converted into 0.674 of a share of Y Common Stock.") is None
    assert parse_cash_terms("Each share of X was exchanged for USD 7.60 in cash and 0.2 shares of Y.") is None
    assert parse_cash_terms(REAL_CASH_SENTENCE + " Each Preferred Share was exchanged for USD 25.00 in cash.") is None


def test_an_amendment_that_says_filed_in_error_is_recognised():
    n = notice_b(form="25-NSE/A", terms=REAL_WITHDRAWAL)
    assert n.is_amendment and n.withdraws_original
    plain = notice_b(form="25-NSE/A", terms="This amendment corrects the file number.")
    assert plain.is_amendment and not plain.withdraws_original


def test_class_descriptions_are_split_only_when_they_can_be():
    assert [c.kind for c in classes_named("Common Stock; Warrants, each exercisable for one share")] == [
        EQUITY, "warrant"]
    assert classes_named("Class A Common Stock")[0].designator == "A"
    assert classes_named("2.400% Notes, Series A, due 2024")[0].kind == "debt"
    assert classes_named("Gizmo interests") is None
    assert classes_named("Common Stock", delimited=False) is None


def test_sec_issuer_files_parse_to_dated_observations():
    rows = parse_cover_page_instance(cover_instance(CIK_ONE, "FIXTURE", [("Common Stock", "FWID", "NYSE")]),
                                     accession="acc-1", filed="2023-11-01")
    r, = rows
    assert (r.cik, r.ticker, r.exchange, r.knowable_at) == (CIK_ONE, "FWID", "NYSE", pd.Timestamp("2023-11-02"))
    cur = parse_company_tickers_exchange(company_tickers_exchange([(int(CIK_ONE), "FIXTURE", "fwid", "NYSE")]),
                                         fetched="2024-06-03")
    assert cur[0].pit_safe is False and cur[0].knowable_at == pd.Timestamp("2024-06-03")
    ev = parse_submission_events(submissions_json(CIK_ONE, [("8-K", "2024-02-01", "acc-8", "1.03,9.01"),
                                                            ("10-K", "2024-02-02", "acc-k", "")]))
    assert [(e.item, e.knowable_at) for e in ev] == [("1.03", pd.Timestamp("2024-02-02"))]


# ---------------------------------------------------------------------------
# The rule: applied only when unambiguous
# ---------------------------------------------------------------------------

def test_an_unambiguous_link_applies_the_notice_as_delisted_with_the_provision_in_the_note(widgets):
    s, sid = widgets
    rep = apply_form25_notices(s, [notice_b()])
    assert rep.applied == [("9990000901-24-000001", sid, "delisted")]
    st = StatusStore(s).status_as_of(sid, AS_OF)
    assert st.status is HistoryStatus.DELISTED and not st.failure_confirmed and not st.confirmed_failure
    assert st.effective_date == date(2024, 3, 25) and st.evidence_date == date(2024, 3, 15)
    assert "12d2-2(b)" in st.note and "initiated by exchange" in st.note
    assert StatusStore(s).status_as_of(sid, date(2024, 3, 14)).status is HistoryStatus.UNRESOLVED
    assert apply_form25_notices(s, [notice_b()]).unchanged == 1


def test_a_notice_about_another_class_of_the_issuer_is_never_applied(widgets):
    s, sid = widgets
    rep = apply_form25_notices(s, [notice_b(class_text="4.250% Notes due 2024", provision="(a)(2)")])
    (_, decision), = rep.unresolved
    assert rep.applied == [] and decision.reason_code == "no_linked_security_of_named_class"
    assert [c.security_id for c in decision.candidates] == [sid]
    assert s.query(SecurityStatusEvidence).count() == 0


def test_an_ambiguous_issuer_is_never_applied(ev_session):
    s = ev_session
    a = make_security(s, "99000610", "FIXA", date(2023, 1, 3))
    b = make_security(s, "99000620", "FIXB", date(2023, 1, 3))
    link_by_cover(s, CIK_TWO, [("Class A Common Stock", "FIXA", "NYSE"), ("Class B Common Stock", "FIXB", "NYSE")])
    # "Common Stock" names no class letter and the issuer has two common stocks
    rep = apply_form25_notices(s, [notice_b(cik=CIK_TWO)])
    (_, d), = rep.unresolved
    assert rep.applied == [] and not d.linked and {c.security_id for c in d.candidates} == {a, b}
    with pytest.raises(TypeError):
        bool(d)
    assert s.query(SecurityStatusEvidence).count() == 0
    # the class letter decides it
    rep = apply_form25_notices(s, [notice_b(cik=CIK_TWO, class_text="Class B Common Stock",
                                            accession="9990000901-24-000002")])
    assert [x[1] for x in rep.applied] == [b] and rep.unresolved == []


def test_two_securities_of_the_same_named_class_are_ambiguous(ev_session):
    s = ev_session
    make_security(s, "99000610", "FIXA", date(2023, 1, 3))
    make_security(s, "99000620", "FIXW", date(2023, 1, 3))
    link_by_cover(s, CIK_TWO, [("Class A ordinary shares", "FIXA", "NYSE"), ("Class A ordinary shares", "FIXW", "NYSE")])
    d = decide_link(s, cik=CIK_TWO, class_text="Class A Ordinary Shares", event_date=date(2024, 3, 15),
                    knowledge_date=AS_OF)
    assert d.reason_code == "ambiguous_class" and not d.linked


def test_links_are_dated_and_point_in_time(widgets):
    s, sid = widgets
    # observed after the event: not used
    late = decide_link(s, cik=CIK_ONE, class_text="Common Stock", event_date=date(2023, 6, 1), knowledge_date=AS_OF)
    assert late.reason_code == "no_link"
    # too old
    stale = decide_link(s, cik=CIK_ONE, class_text="Common Stock", event_date=date(2025, 6, 1), knowledge_date=AS_OF)
    assert stale.reason_code == "no_link"
    # not yet knowable
    early = decide_link(s, cik=CIK_ONE, class_text="Common Stock", event_date=date(2024, 3, 15),
                        knowledge_date=date(2023, 11, 1))
    assert early.reason_code == "no_link"
    # a current-only file cannot support an earlier event
    propose_from_current_tickers(s, parse_company_tickers_exchange(
        company_tickers_exchange([(int(CIK_ONE), "FIXTURE", "FWID", "NYSE")]), fetched="2024-06-03"))
    assert decide_link(s, cik=CIK_ONE, class_text="Common Stock", event_date=date(2023, 6, 1),
                       knowledge_date=AS_OF).reason_code == "no_link"


def test_a_link_learned_late_makes_the_event_knowable_late(ev_session):
    s = ev_session
    sid = make_security(s, "99000510", "FWID", date(2023, 1, 3))
    record_manual_link(s, cik=CIK_ONE, security_id=sid, observed_on=date(2024, 1, 2), known_at=date(2024, 9, 1),
                       actor="reviewer-1", class_text="Common Stock", reason="read the 10-K cover page")
    rep = apply_form25_notices(s, [notice_b()])
    assert [x[1] for x in rep.applied] == [sid]
    assert StatusStore(s).status_as_of(sid, date(2024, 8, 31)).status is HistoryStatus.UNRESOLVED
    assert StatusStore(s).status_as_of(sid, date(2024, 9, 1)).status is HistoryStatus.DELISTED
    # and with a knowledge date before the link was known, nothing is applied
    s2 = apply_form25_notices(s, [notice_b(accession="9990000901-24-000009")], knowledge_date=date(2024, 6, 1))
    assert s2.applied == [] and s2.unresolved[0][1].reason_code == "no_link"


def test_weak_and_rejected_links_are_never_applied(ev_session):
    s = ev_session
    sid = make_security(s, "99000510")
    # the ticker is only inferred on the filing date: the cover-page link is weak
    apply_ticker_intervals(s, build_ticker_intervals([
        TickerObservation(sid, "FWID", date(2023, 10, 2), date(2023, 10, 27), "sec_ftd", date(2023, 11, 15))],
        max_edge_days=7))
    rep = link_by_cover(s, CIK_ONE, [("Common Stock", "FWID", "NYSE")], filed="2023-10-31")
    assert [link.confidence for link in rep.recorded] == [LinkConfidence.WEAK]
    d = decide_link(s, cik=CIK_ONE, class_text="Common Stock", event_date=date(2024, 3, 15), knowledge_date=AS_OF)
    assert d.reason_code == "no_linked_security_of_named_class" and not d.linked

    record_manual_link(s, cik=CIK_ONE, security_id=sid, observed_on=date(2024, 1, 2), known_at=date(2024, 1, 2),
                       actor="reviewer-1", class_text="Common Stock", reason="cover page")
    assert decide_link(s, cik=CIK_ONE, class_text="Common Stock", event_date=date(2024, 3, 15),
                       knowledge_date=AS_OF).linked
    CikLinkStore(s).reject(CIK_ONE, sid, date(2024, 2, 1), "reviewer-2", "wrong issuer")
    after = decide_link(s, cik=CIK_ONE, class_text="Common Stock", event_date=date(2024, 3, 15), knowledge_date=AS_OF)
    assert not after.linked and after.reason_code == "no_link"
    assert decide_link(s, cik=CIK_ONE, class_text="Common Stock", event_date=date(2024, 3, 15),
                       knowledge_date=date(2024, 1, 31)).linked


def test_removal_from_another_venue_is_not_applied(ev_session):
    s = ev_session
    make_security(s, "99000510", "FWID", date(2023, 1, 3))
    link_by_cover(s, CIK_ONE, [("Common Stock", "FWID", "NASDAQ")])
    rep = apply_form25_notices(s, [notice_b(exchange=(NYSE_CIK, "NEW YORK STOCK EXCHANGE LLC"))])
    assert rep.applied == [] and rep.unresolved[0][1].reason_code == "exchange_mismatch"
    rep = apply_form25_notices(s, [notice_b(accession="9990000902-24-000001",
                                            exchange=(NASDAQ_CIK, "The Nasdaq Stock Market LLC"))])
    assert len(rep.applied) == 1


def test_unreadable_class_text_is_unresolved_not_guessed(widgets):
    s, _ = widgets
    wrapped = parse_form25_submission(form25_issuer(accession="a-2", filed="2024-03-15", cik=CIK_ONE,
                                                    name="FIXTURE WIDGETS INC",
                                                    class_lines=["Common Stock, par value $0.01", "and Warrants"]))
    rep = apply_form25_notices(s, [wrapped])
    assert rep.applied == [] and rep.unresolved[0][1].reason_code == "class_text_not_machine_readable"


def test_amendments_are_never_delistings_and_a_withdrawal_restores_active(widgets):
    s, sid = widgets
    apply_form25_notices(s, [notice_b()])
    rep = apply_form25_notices(s, [notice_b(form="25-NSE/A", accession="9990000901-24-000003",
                                            terms="This amendment corrects the file number.", filed="2024-03-18")])
    assert rep.applied == [] and "amendment" in rep.skipped[0][1]
    rep = apply_form25_notices(s, [notice_b(form="25-NSE/A", accession="9990000901-24-000004", terms=REAL_WITHDRAWAL,
                                            filed="2024-03-20")])
    assert rep.applied == [("9990000901-24-000004", sid, "active")]
    assert StatusStore(s).status_as_of(sid, date(2024, 3, 19)).status is HistoryStatus.DELISTED
    assert StatusStore(s).status_as_of(sid, date(2024, 3, 21)).status is HistoryStatus.ACTIVE


def test_an_exchange_initiated_removal_is_a_failure_only_by_explicit_policy(widgets):
    s, sid = widgets
    apply_form25_notices(s, [notice_b()], treat_exchange_initiated_as_failure=True)
    assert StatusStore(s).status_as_of(sid, AS_OF).confirmed_failure
    s2_voluntary = notice_b(accession="9990000901-24-000005", provision="(c)")
    assert s2_voluntary.provision.voluntary is True


def test_link_rows_validate_and_are_append_only(widgets):
    from app.models.pit_evidence import CikSecurityLink
    from app.models.security_master import ImmutableRecordError

    s, sid = widgets
    with pytest.raises(ValueError):
        CikLink(cik="12x", security_id=sid, source="manual", confidence="strong", basis="b",
                observed_on=date(2024, 1, 2), known_at=date(2024, 1, 2))
    with pytest.raises(ValueError, match="cannot be known before"):
        CikLink(cik=CIK_ONE, security_id=sid, source="manual", confidence="strong", basis="b",
                observed_on=date(2024, 1, 2), known_at=date(2024, 1, 1))
    with pytest.raises(KeyError):
        CikLinkStore(s).record(CikLink(cik=CIK_ONE, security_id="QS999999999", source="manual", confidence="strong",
                                       basis="b", observed_on=date(2024, 1, 2), known_at=date(2024, 1, 2)))
    row = s.query(CikSecurityLink).first()
    row.ticker = "OTHER"
    with pytest.raises(ImmutableRecordError):
        s.flush()
    s.rollback()
