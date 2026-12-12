"""Ticker validity intervals: an observed core, inferred edges and gaps that are reported as
inferred, conflicts flagged and never merged. Everything is invented."""
from __future__ import annotations

from datetime import date

import pytest

from app.models.security_master import Security, SecurityReviewFlag
from data.security_master.identifiers import IdentifierMapping, IdentifierType, ValidationStatus
from data.security_master.registry import ResolutionOutcome, SecurityRegistry
from data.security_master.status import universe_as_of
from data.security_master.ticker_intervals import (INFERRED_BETWEEN, INFERRED_EDGE, OBSERVED, TickerObservation,
                                                   apply_ticker_intervals, build_ticker_intervals,
                                                   observations_from_registry)
import identifier_fakes as fk
from evidence_fakes import ev_session, make_security  # noqa: F401  (fixture)

T = IdentifierType.TICKER


def obs(sid, ticker, first, last, known=None, source="sec_ftd", pit_safe=True):
    return TickerObservation(sid, ticker, first, last, source, known or last, pit_safe=pit_safe)


@pytest.fixture
def two(ev_session):
    a = make_security(ev_session, "99000110")
    b = make_security(ev_session, "99000220")
    return ev_session, a, b


def test_observed_core_inferred_gap_and_edges(two):
    s, a, _ = two
    build = build_ticker_intervals([obs(a, "FAKE", date(2024, 1, 2), date(2024, 1, 12), date(2024, 1, 30)),
                                    obs(a, "FAKE", date(2024, 2, 1), date(2024, 2, 9), date(2024, 2, 28))],
                                   max_gap_days=45, max_edge_days=7)
    assert [(i.start, i.end) for i in build.of(OBSERVED)] == [(date(2024, 1, 2), date(2024, 1, 12)),
                                                              (date(2024, 2, 1), date(2024, 2, 9))]
    gap, = build.of(INFERRED_BETWEEN)
    assert (gap.start, gap.end) == (date(2024, 1, 13), date(2024, 1, 31))
    assert gap.known_at == date(2024, 2, 28)          # knowable once both bounding observations are
    edges = sorted((i.start, i.end) for i in build.of(INFERRED_EDGE))
    assert edges == [(date(2023, 12, 26), date(2024, 1, 1)), (date(2024, 2, 10), date(2024, 2, 16))]


def test_a_date_that_was_not_observed_is_never_resolved(two):
    s, a, _ = two
    apply_ticker_intervals(s, build_ticker_intervals(
        [obs(a, "FAKE", date(2024, 1, 2), date(2024, 1, 12), date(2024, 1, 30)),
         obs(a, "FAKE", date(2024, 2, 1), date(2024, 2, 9), date(2024, 2, 28))]))
    reg = SecurityRegistry(s)
    observed = reg.resolve(T, "FAKE", date(2024, 1, 5))
    assert observed.outcome is ResolutionOutcome.RESOLVED and observed.security_id == a

    gap_default = reg.resolve(T, "FAKE", date(2024, 1, 20))
    assert gap_default.outcome is ResolutionOutcome.UNKNOWN and gap_default.reason_code == "only_inferred"
    assert gap_default.candidates == (a,) and "not observed" in gap_default.reason
    gap = reg.resolve(T, "FAKE", date(2024, 1, 20), include_inferred=True)
    assert gap.outcome is ResolutionOutcome.INFERRED and gap.inferred and not gap.resolved
    assert gap.security_id == a and gap.reason_code == "inferred_mapping"

    # point in time: before the second observation was published the gap was not inferable
    early = reg.resolve(T, "FAKE", date(2024, 1, 20), include_inferred=True, knowledge_date=date(2024, 2, 1))
    assert early.outcome is ResolutionOutcome.UNKNOWN
    # an inferred interval never puts a security in a universe
    assert universe_as_of(s, date(2024, 1, 20)).n_total == 0
    assert universe_as_of(s, date(2024, 1, 5)).n_total == 1


def test_a_long_gap_is_not_inferred_and_a_contradiction_cuts_inference(two):
    s, a, b = two
    k = date(2024, 6, 1)
    build = build_ticker_intervals([
        obs(a, "FAKE", date(2024, 1, 2), date(2024, 1, 5), k),
        obs(a, "FAKE", date(2024, 4, 1), date(2024, 4, 5), k),         # 86-day gap before it: too long
        obs(a, "FAKE", date(2024, 5, 1), date(2024, 5, 3), k),
        obs(b, "FAKE", date(2024, 4, 7), date(2024, 4, 8), k),         # FAKE meant b inside the second gap
    ], max_gap_days=45, max_edge_days=7)
    assert not [i for i in build.intervals if i.security_id == a and i.certainty == INFERRED_BETWEEN]
    assert not [i for i in build.intervals if i.security_id == a and i.start <= date(2024, 4, 7) <= i.end]
    b_before, = [i for i in build.of(INFERRED_EDGE) if i.security_id == b and i.end < date(2024, 4, 7)]
    assert (b_before.start, b_before.end) == (date(2024, 4, 6), date(2024, 4, 6))   # cut at a's last day


def test_no_edge_is_inferred_past_the_date_the_observation_was_known(two):
    s, a, _ = two
    build = build_ticker_intervals([obs(a, "FAKE", date(2024, 1, 2), date(2024, 1, 5), date(2024, 1, 5))])
    assert not [i for i in build.of(INFERRED_EDGE) if i.start > date(2024, 1, 5)]


def test_conflicting_observations_are_flagged_and_both_kept(two):
    s, a, b = two
    build = build_ticker_intervals([obs(a, "SAME", date(2024, 3, 1), date(2024, 3, 10)),
                                    obs(b, "SAME", date(2024, 3, 8), date(2024, 3, 20))])
    c, = build.conflicts
    assert (c.start, c.end, c.security_ids) == (date(2024, 3, 8), date(2024, 3, 10), tuple(sorted((a, b))))
    report = apply_ticker_intervals(s, build)
    assert report.flags_raised == 1
    assert s.query(SecurityReviewFlag).filter_by(kind="ticker_observation_conflict").count() == 1
    res = SecurityRegistry(s).resolve(T, "SAME", date(2024, 3, 9))
    assert res.outcome is ResolutionOutcome.AMBIGUOUS and set(res.candidates) == {a, b}
    assert SecurityRegistry(s).resolve(T, "SAME", date(2024, 3, 2)).security_id == a
    # re-applying raises no second flag and adds nothing
    again = apply_ticker_intervals(s, build)
    assert again.flags_raised == 0 and again.observed_added == 0 and again.inferred_added == 0


def test_current_sources_are_compared_never_used(two):
    s, a, _ = two
    build = build_ticker_intervals([
        obs(a, "FAKE", date(2024, 1, 2), date(2024, 1, 12)),
        obs(a, "FAKE", date(2024, 1, 10), date(2024, 1, 10), source="openfigi", pit_safe=False),
        obs(a, "NEWT", date(2024, 1, 11), date(2024, 1, 11), source="alpaca:assets", pit_safe=False),
        obs(a, "NEWT", date(2024, 6, 1), date(2024, 6, 1), source="alpaca:assets", pit_safe=False),
    ])
    assert {i.source for i in build.intervals} <= {"sec_ftd", "ticker_intervals:inferred_edge"}
    assert [c.verdict for c in build.current_checks] == ["corroborates", "differs", "uncorroborated"]


def test_a_rebuild_withdraws_inference_that_is_no_longer_supported(two):
    s, a, b = two
    first = [obs(a, "FAKE", date(2024, 1, 2), date(2024, 1, 5), date(2024, 1, 20)),
             obs(a, "FAKE", date(2024, 1, 29), date(2024, 2, 2), date(2024, 2, 16))]
    r1 = apply_ticker_intervals(s, build_ticker_intervals(first, max_edge_days=0))
    assert r1.inferred_added == 1
    reg = SecurityRegistry(s)
    assert reg.resolve(T, "FAKE", date(2024, 1, 15), include_inferred=True).outcome is ResolutionOutcome.INFERRED
    # a later observation shows FAKE was b's inside the gap: the inferred row is withdrawn
    later = first + [obs(b, "FAKE", date(2024, 1, 15), date(2024, 1, 16), date(2024, 3, 1))]
    r2 = apply_ticker_intervals(s, build_ticker_intervals(later, max_edge_days=0))
    assert r2.inferred_withdrawn == 1
    now = reg.resolve(T, "FAKE", date(2024, 1, 10), include_inferred=True)
    assert now.outcome is ResolutionOutcome.UNKNOWN
    # what was knowable before the correction is still readable
    before = reg.resolve(T, "FAKE", date(2024, 1, 10), include_inferred=True, knowledge_date=date(2024, 2, 20))
    assert before.outcome is ResolutionOutcome.INFERRED
    assert len(observations_from_registry(s)) == 3


def test_inferred_rows_cannot_create_or_match_a_security(ev_session):
    with pytest.raises(ValueError, match="only a ticker mapping can be inferred"):
        IdentifierMapping("x", IdentifierType.CUSIP, fk.cusip("99000110"), date(2024, 1, 2), "t",
                          ValidationStatus.INFERRED)
    report = SecurityRegistry(ev_session).ingest([
        IdentifierMapping("g", T, "FAKE", date(2024, 1, 2), "t", ValidationStatus.INFERRED,
                          date(2024, 1, 2), date(2024, 1, 9))])
    assert report.created == [] and report.deferred and ev_session.query(Security).count() == 0
