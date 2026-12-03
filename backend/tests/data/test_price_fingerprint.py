"""Price-bar fingerprint: exact definition, and that it only corroborates or flags."""
from __future__ import annotations

import hashlib
from datetime import date, timedelta
from typing import List

import pytest

from app.models.security_master import (Security, SecurityIdentifierMapping, SecurityPriceFingerprint,
                                        SecurityReviewFlag)
from data.security_master.fingerprint import (FINGERPRINT_ALGO, FINGERPRINT_BARS, FLAG_FINGERPRINT_MISMATCH,
                                              FingerprintError, FingerprintOutcome, FingerprintStore,
                                              canonical_line, check_series, compare_fingerprints,
                                              compute_fingerprint)
from data.security_master.raw_prices import RawBar
from data.security_master.registry import SecurityRegistry


def bars(n: int, start: date = date(2020, 1, 1), base: float = 10.0, step: float = 0.25) -> List[RawBar]:
    out = []
    for i in range(n):
        c = base + i * step
        out.append(RawBar(start + timedelta(days=i), c - 0.1, c + 0.2, c - 0.3, c, 1000.0 + i))
    return out


# ---------------------------------------------------------------------------
# Definition
# ---------------------------------------------------------------------------

def test_canonical_line_is_exactly_date_ohlc_4dp_and_integer_volume():
    bar = RawBar(date(2020, 1, 2), 12.5, 13.0, 12.25, 12.75, 1500.0)
    assert canonical_line(bar) == "2020-01-02|12.5000|13.0000|12.2500|12.7500|1500"


def test_prices_round_half_even_to_four_decimals_and_volume_to_whole():
    bar = RawBar(date(2020, 1, 2), 12.34565, 12.34575, 0.00005, 0.00015, 10.5)
    assert canonical_line(bar) == "2020-01-02|12.3456|12.3458|0.0000|0.0002|10"
    assert canonical_line(RawBar(date(2020, 1, 2), 1, 1, 1, 1, 11.5)).endswith("|12")


def test_digest_is_sha256_of_algo_header_and_twenty_lines():
    series = bars(25)
    fp = compute_fingerprint(series, "vendor_a")
    lines = [canonical_line(b) for b in series[:20]]
    expected = hashlib.sha256(("qt-fp-v1\n" + "\n".join(lines)).encode("utf-8")).hexdigest()
    assert FINGERPRINT_ALGO == "qt-fp-v1" and FINGERPRINT_BARS == 20
    assert fp.complete and fp.n_bars == 20 and fp.digest == expected
    assert fp.first_bar_date == date(2020, 1, 1) and fp.last_bar_date == date(2020, 1, 20)
    assert fp.lines == tuple(lines)


def test_only_the_first_twenty_bars_matter_and_order_does_not():
    series = bars(40)
    changed_later = series[:20] + [RawBar(b.bar_date, 1, 1, 1, 1, 1) for b in series[20:]]
    assert compute_fingerprint(series, "v").digest == compute_fingerprint(changed_later, "v").digest
    assert compute_fingerprint(list(reversed(series)), "v").digest == compute_fingerprint(series, "v").digest


def test_vendor_name_is_not_hashed():
    series = bars(20)
    assert compute_fingerprint(series, "a").digest == compute_fingerprint(series, "b").digest


def test_fewer_than_twenty_bars_gives_no_digest():
    fp = compute_fingerprint(bars(19), "v")
    assert not fp.complete and fp.digest is None and fp.n_bars == 19
    assert compute_fingerprint([], "v").n_bars == 0
    other = compute_fingerprint(bars(30), "v")
    assert compare_fingerprints(fp, other).outcome is FingerprintOutcome.INCONCLUSIVE
    assert compare_fingerprints(fp, fp).outcome is FingerprintOutcome.INCONCLUSIVE


def test_null_field_or_duplicate_date_in_window_is_an_error_not_a_skip():
    series = bars(25)
    series[3] = RawBar(series[3].bar_date, 1.0, 1.0, 1.0, float("nan"), 10.0)
    with pytest.raises(FingerprintError):
        compute_fingerprint(series, "v")
    dup = bars(25)
    dup[5] = RawBar(dup[4].bar_date, 1, 1, 1, 1, 1)
    with pytest.raises(FingerprintError):
        compute_fingerprint(dup, "v")


def test_adjusted_prices_change_the_fingerprint_after_a_corporate_action():
    """Why raw only: a dividend rescales every earlier adjusted bar, so the same
    security's adjusted fingerprint changes although nothing about it did."""
    raw = bars(30)
    factor = 1 - 0.5 / 20.0          # back-adjustment for a later 0.50 dividend
    adjusted = [RawBar(b.bar_date, b.open * factor, b.high * factor, b.low * factor, b.close * factor, b.volume)
                for b in raw]
    assert compute_fingerprint(raw, "v").digest == compute_fingerprint(list(raw), "v").digest
    assert compute_fingerprint(adjusted, "v").digest != compute_fingerprint(raw, "v").digest


# ---------------------------------------------------------------------------
# Comparison
# ---------------------------------------------------------------------------

def test_compare_match_mismatch_and_inconclusive():
    a = compute_fingerprint(bars(25), "v")
    same = compute_fingerprint(bars(40), "v")
    other_company = compute_fingerprint(bars(25, base=55.0), "v")
    other_vendor = compute_fingerprint(bars(25, base=55.0), "w")
    later_start = compute_fingerprint(bars(25, start=date(2021, 3, 1), base=55.0), "v")

    assert compare_fingerprints(a, same).outcome is FingerprintOutcome.MATCH
    assert compare_fingerprints(a, other_company).outcome is FingerprintOutcome.MISMATCH
    assert compare_fingerprints(a, other_vendor).outcome is FingerprintOutcome.INCONCLUSIVE
    assert compare_fingerprints(a, later_start).outcome is FingerprintOutcome.INCONCLUSIVE


def test_check_series_tolerates_history_extended_backwards():
    original = bars(30, start=date(2020, 1, 1))
    stored = compute_fingerprint(original, "v")
    earlier = bars(10, start=date(2019, 12, 1), base=5.0)
    assert check_series(stored, earlier + original, "v").outcome is FingerprintOutcome.MATCH
    assert compute_fingerprint(earlier + original, "v").digest != stored.digest


def test_check_series_detects_changed_and_missing_bars():
    original = bars(30)
    stored = compute_fingerprint(original, "v")

    reassigned = bars(30, base=80.0)                       # same dates, a different company's prices
    res = check_series(stored, reassigned, "v")
    assert res.outcome is FingerprintOutcome.MISMATCH and "different values" in res.reason

    new_listing = bars(30, start=date(2023, 5, 1), base=80.0)   # ticker now starts at a later IPO
    res = check_series(stored, new_listing, "v")
    assert res.outcome is FingerprintOutcome.MISMATCH and "absent" in res.reason

    assert check_series(stored, reassigned, "another_vendor").outcome is FingerprintOutcome.INCONCLUSIVE
    assert check_series(stored, original[:10], "v").outcome is FingerprintOutcome.INCONCLUSIVE


# ---------------------------------------------------------------------------
# Store: corroborate or flag, never identify
# ---------------------------------------------------------------------------

def _counts(session):
    return (session.query(Security).count(), session.query(SecurityIdentifierMapping).count())


def test_fingerprint_cannot_create_a_security(sm_session):
    store = FingerprintStore(sm_session)
    with pytest.raises(KeyError):
        store.verify_or_register("QS000000001", "v", bars(30))
    assert _counts(sm_session) == (0, 0)
    assert sm_session.query(SecurityPriceFingerprint).count() == 0


def test_register_then_match_changes_nothing_else(sm_session):
    sid = SecurityRegistry(sm_session).create_security("test")
    store = FingerprintStore(sm_session)
    before = _counts(sm_session)

    first = store.verify_or_register(sid, "v", bars(30))
    assert first.registered and first.outcome is FingerprintOutcome.INCONCLUSIVE
    again = store.verify_or_register(sid, "v", bars(45))
    assert again.outcome is FingerprintOutcome.MATCH and not again.registered and not again.flagged

    assert _counts(sm_session) == before
    assert sm_session.query(SecurityPriceFingerprint).count() == 1
    assert sm_session.query(SecurityReviewFlag).count() == 0
    assert store.get(sid, "v").digest == compute_fingerprint(bars(30), "v").digest


def test_short_series_is_not_registered(sm_session):
    sid = SecurityRegistry(sm_session).create_security("test")
    res = FingerprintStore(sm_session).verify_or_register(sid, "v", bars(19))
    assert res.outcome is FingerprintOutcome.INCONCLUSIVE and not res.registered
    assert sm_session.query(SecurityPriceFingerprint).count() == 0


def test_mismatch_raises_a_review_flag_and_touches_no_id_or_mapping(sm_session):
    reg = SecurityRegistry(sm_session)
    sid = reg.create_security("test")
    store = FingerprintStore(sm_session)
    store.verify_or_register(sid, "v", bars(30))
    before = _counts(sm_session)
    stored_digest = store.get(sid, "v").digest

    res = store.verify_or_register(sid, "v", bars(30, base=80.0))
    assert res.outcome is FingerprintOutcome.MISMATCH and res.flagged and not res.registered

    flag = sm_session.query(SecurityReviewFlag).one()
    assert flag.kind == FLAG_FINGERPRINT_MISMATCH and flag.security_id == sid
    assert _counts(sm_session) == before                      # no ID created or merged, no mapping changed
    assert sm_session.query(SecurityPriceFingerprint).count() == 1
    assert store.get(sid, "v").digest == stored_digest        # stored fingerprint not overwritten


def test_identical_fingerprints_on_two_ids_do_not_merge_them(sm_session):
    reg = SecurityRegistry(sm_session)
    a, b = reg.create_security("test"), reg.create_security("test")
    store = FingerprintStore(sm_session)
    store.verify_or_register(a, "v", bars(30))
    store.verify_or_register(b, "v", bars(30))
    assert compare_fingerprints(store.get(a, "v"), store.get(b, "v")).outcome is FingerprintOutcome.MATCH
    assert sm_session.query(Security).count() == 2 and reg.exists(a) and reg.exists(b)
