"""Statement parsing from SEC companyfacts: newest periods must not be dropped.

Fixtures (tests/fixtures/sec_statements) are trimmed copies of SEC's public
companyfacts JSON fetched 2026-12-01 (only the concepts the parser reads, 10-K /
10-Q entries ending 2024-06-01 or later), plus the co-registrant files for the
combined filings. Nothing here touches the network.

Why each company was stale in production:
  ORCL  fiscal quarter ended 2026-08-31 carries SEC's label fy 2026 / Q1, the same
        label as the quarter ended 2025-08-31: one label, one row, so the newer one
        was dropped.
  BXP   its 10-Qs carry fp "FY": the quarter cannot be read from fp, the period was
        skipped.
  NEE, PLD  (and DUK, CEG, PEG, BXP's Q3) combined filings: SEC files the newer
        10-Qs' facts under a co-registrant's CIK, so the issuer's own companyfacts
        stops at its last older filing.
  C     SEC's companyfacts holds no fact of Citigroup's 2026 10-Qs at all.
"""
import copy
import json
import pathlib

import pytest

from app.services import sec_edgar_service as sec

FX = pathlib.Path(__file__).parent / "fixtures" / "sec_statements"


def load(name):
    return json.loads((FX / f"{name}.json").read_text())


def rows(name, ticker="X"):
    return sec.parse_financials(load(f"facts_{name}"), "0000000001", 1, ticker)


def periods(rs):
    return [r["period"] for r in rs]


def val(row, field):
    return json.loads(row[field])["value"] if row[field] else None


SUBS = load("submissions")


def test_orcl_newer_quarter_with_a_repeated_sec_label_is_kept():
    rs = rows("orcl")
    by_end = {r["period_end_date"]: r for r in rs}
    assert by_end["2026-08-31"]["period"] == "2027-Q1" and by_end["2026-08-31"]["filed_date"] == "2026-09-11"
    assert val(by_end["2026-08-31"], "revenue") == 19345000000
    assert by_end["2025-08-31"]["period"] == "2026-Q1"           # the earlier one keeps SEC's label


def test_bxp_ten_q_with_fp_fy_is_read_from_its_dates():
    rs = {r["period_end_date"]: r for r in rows("bxp")}
    assert rs["2026-06-30"]["period"] == "2026-Q2" and rs["2026-06-30"]["fiscal_quarter"] == 2
    assert rs["2026-03-31"]["period"] == "2026-Q1" and rs["2026-03-31"]["filed_date"] == "2026-05-07"
    assert val(rs["2026-03-31"], "revenue") == 872148000
    assert val(rs["2026-03-31"], "net_income") == 101576000


@pytest.mark.parametrize("end,fye,want", [
    ("2026-03-31", (2025, 12), (2026, 1)), ("2026-09-30", (2025, 12), (2026, 3)),
    ("2026-08-31", (2026, 5), (2027, 1)),           # Oracle, FY ends May
    ("2025-04-27", (2026, 1), (2026, 1)),           # NVIDIA-style 52/53 week year ending in January
    ("2025-12-28", (2025, 9), (2026, 1)),           # a December quarter of a September year
    ("2026-12-31", (2025, 12), None),               # year end is not a 10-Q
])
def test_quarter_is_derived_from_months_since_year_end(end, fye, want):
    assert sec._derived_quarter(end, fye) == want


def test_a_metric_the_company_does_not_report_stays_null():
    rs = {r["period_end_date"]: r for r in rows("bxp")}
    q = rs["2026-03-31"]
    for field in ("rd_expense", "ebitda"):
        assert q[field] is None


def accessions(name):
    r = SUBS[name]["filings"]["recent"]
    return {a: f for a, f in zip(r["accessionNumber"], r["form"])}


REGISTRANTS = {  # from each filing's SGML header on www.sec.gov
    "0000753308-26-000060": ["0000753308", "0000037634"], "0000753308-26-000081": ["0000753308", "0000037634"],
    "0001193125-26-323746": ["0001045609", "0001045610"], "0001193125-26-436160": ["0001045609", "0001045610"],
}


def merged(name, coreg, cik, **kw):
    facts = load(f"facts_{name}")
    out = sec.merge_coregistrant_facts(
        facts, {"filings": SUBS[name.upper()]["filings"]} if name.upper() in SUBS else None, cik,
        fetch_facts=lambda c: load(coreg) if c == kw.get("coreg_cik") else None,
        registrants=lambda c, a: REGISTRANTS.get(a, []))
    return facts, out


def test_nee_combined_filings_under_the_co_registrant_are_found():
    assert periods(rows("nee"))[0] == "2026-Q1"                          # today: stops at Q1
    facts, m = merged("nee", "facts_nee_coreg_fpl", "0000753308", coreg_cik="0000037634")
    assert {x["accession"] for x in m} == {"0000753308-26-000060", "0000753308-26-000081"}
    rs = {r["period_end_date"]: r for r in sec.parse_financials(facts, "0000753308", 1, "NEE")}
    q3 = rs["2026-09-30"]
    assert q3["period"] == "2026-Q3" and q3["filed_date"] == "2026-10-21" and q3["form"] == "10-Q"
    assert val(q3, "revenue") == 8100000000 and val(q3, "net_income") == 4775000000
    assert rs["2026-06-30"]["filed_date"] == "2026-07-24"
    assert q3["gross_profit"] is None                                    # not in the filing: stays null


def test_pld_combined_filings_under_the_operating_partnership_are_found():
    facts, m = merged("pld", "facts_pld_coreg_lp", "0001045609", coreg_cik="0001045610")
    assert len(m) == 2
    rs = {r["period_end_date"]: r for r in sec.parse_financials(facts, "0001045609", 1, "PLD")}
    assert val(rs["2026-09-30"], "revenue") == 2387518000 and rs["2026-09-30"]["filed_date"] == "2026-10-28"


def test_co_registrant_facts_that_do_not_reconcile_are_not_merged():
    facts = load("facts_nee")
    co = load("facts_nee_coreg_fpl")
    for tag, body in co["facts"]["us-gaap"].items():          # a different entity's numbers
        for es in body["units"].values():
            for e in es:
                e["val"] = (e["val"] or 0) * 1.7
    out = sec.merge_coregistrant_facts(facts, {"filings": SUBS["NEE"]["filings"]}, "0000753308",
                                       fetch_facts=lambda c: copy.deepcopy(co), registrants=lambda c, a: REGISTRANTS[a])
    assert out == []
    assert periods(sec.parse_financials(facts, "x", 1, "NEE"))[0] == "2026-Q1"


def test_nothing_to_merge_when_the_issuer_already_has_every_filing():
    facts = load("facts_ttwo")
    calls = []
    out = sec.merge_coregistrant_facts(facts, {"filings": SUBS["TTWO"]["filings"]}, "0000946581",
                                       fetch_facts=lambda c: calls.append(c), registrants=lambda c, a: calls.append(a) or [])
    assert out == [] and calls == []


def test_citigroup_has_no_2026_facts_at_sec_so_nothing_is_invented():
    """SEC companyfacts holds no fact of Citigroup's three 2026 10-Qs (the filing is
    single-registrant). The newest stored period stays the 2025 10-K."""
    facts = load("facts_c")
    assert [m["accession"] for m in sec.missing_periodic_accessions(facts, {"filings": SUBS["C"]["filings"]})] \
        == ["0000831001-26-000019", "0000831001-26-000045", "0000831001-26-000056"]
    out = sec.merge_coregistrant_facts(facts, {"filings": SUBS["C"]["filings"]}, "0000831001",
                                       fetch_facts=lambda c: None, registrants=lambda c, a: ["0000831001"])
    assert out == []
    assert periods(sec.parse_financials(facts, "x", 1, "C"))[0] == "2025-FY"


@pytest.mark.parametrize("name", ["mgm", "ttwo"])
def test_rows_for_companies_that_work_today_are_unchanged(name):
    """Golden rows produced by the parser as it was before this change."""
    golden = json.loads((FX / f"golden_{name}_rows.json").read_text())
    now = sec.parse_financials(load(f"facts_{name}"), "0000000001", 1, name.upper())
    assert json.loads(json.dumps(now, sort_keys=True)) == golden


# ── review round: the merge is strict, off by default, and never changes the issuer's own values ──

def issuer_values(facts):
    return {(t, u, e.get("start"), e.get("end"), e.get("accn")): e["val"] for t, u, e in sec._usgaap_entries(facts)}


def test_merge_is_off_unless_the_setting_is_on(monkeypatch):
    monkeypatch.delenv("STATEMENT_COREGISTRANT_MERGE", raising=False)
    assert sec.coregistrant_merge_enabled() is False
    for v in ("", "  ", "0", "no", "off"):
        monkeypatch.setenv("STATEMENT_COREGISTRANT_MERGE", v)
        assert sec.coregistrant_merge_enabled() is False
    for v in ("1", "true", " YES ", "on"):
        monkeypatch.setenv("STATEMENT_COREGISTRANT_MERGE", v)
        assert sec.coregistrant_merge_enabled() is True


def test_merge_adds_only_newer_periods_and_never_changes_an_existing_value():
    before = issuer_values(load("facts_nee"))
    facts, m = merged("nee", "facts_nee_coreg_fpl", "0000753308", coreg_cik="0000037634")
    assert m and all(x["anchors"] >= sec.MIN_ANCHORS for x in m)
    after = issuer_values(facts)
    assert all(after[k] == v for k, v in before.items())            # nothing of the issuer's was touched
    for (t, u, start, end, accn) in set(after) - set(before):
        assert end > "2026-03-31"                                    # only periods newer than the issuer's newest


def test_a_subsidiary_that_matches_revenue_and_assets_but_not_net_income_is_not_merged():
    """An operating partnership or utility subsidiary shares revenue, assets and cash flow
    with its parent; net income and EPS differ. Zero differences on anchors are required."""
    facts = load("facts_nee")
    before = copy.deepcopy(facts)
    co = load("facts_nee_coreg_fpl")
    changed = 0
    for tag in ("NetIncomeLoss", "EarningsPerShareBasic", "EarningsPerShareDiluted", "ProfitLoss"):
        for es in co["facts"]["us-gaap"].get(tag, {}).get("units", {}).values():
            for e in es:
                e["val"] = e["val"] * 0.8
                changed += 1
    assert changed > 0
    out = sec.merge_coregistrant_facts(facts, {"filings": SUBS["NEE"]["filings"]}, "0000753308",
                                       fetch_facts=lambda c: copy.deepcopy(co), registrants=lambda c, a: REGISTRANTS[a])
    assert out == []
    assert facts == before                                           # not a single stored value changed
    assert periods(sec.parse_financials(facts, "x", 1, "NEE"))[0] == "2026-Q1"


def test_too_few_anchors_or_zero_matches_do_not_count():
    co = load("facts_nee_coreg_fpl")
    only_assets = copy.deepcopy(co)
    only_assets["facts"]["us-gaap"] = {"Assets": only_assets["facts"]["us-gaap"]["Assets"]}
    facts = load("facts_nee")
    assert sec.merge_coregistrant_facts(facts, {"filings": SUBS["NEE"]["filings"]}, "0000753308",
                                        fetch_facts=lambda c: copy.deepcopy(only_assets),
                                        registrants=lambda c, a: REGISTRANTS[a]) == []
    zeros = copy.deepcopy(co)                                        # zero equals zero is not agreement
    base = load("facts_nee")
    for tag in sec._ANCHOR_TAGS:
        for body in (zeros, base):
            for es in body["facts"]["us-gaap"].get(tag, {}).get("units", {}).values():
                for e in es:
                    e["val"] = 0
    assert sec.merge_coregistrant_facts(base, {"filings": SUBS["NEE"]["filings"]}, "0000753308",
                                        fetch_facts=lambda c: copy.deepcopy(zeros),
                                        registrants=lambda c, a: REGISTRANTS[a]) == []


def test_each_co_registrant_is_downloaded_once_and_the_number_of_downloads_is_capped():
    calls = []
    co = load("facts_nee_coreg_fpl")
    facts = load("facts_nee")
    sec.merge_coregistrant_facts(facts, {"filings": SUBS["NEE"]["filings"]}, "0000753308",
                                 fetch_facts=lambda c: calls.append(c) or copy.deepcopy(co),
                                 registrants=lambda c, a: REGISTRANTS[a])
    assert calls == ["0000037634"]                                    # two accessions, one download
    calls.clear()
    many = [f"00000000{i:02d}" for i in range(10, 20)]
    sec.merge_coregistrant_facts(load("facts_nee"), {"filings": SUBS["NEE"]["filings"]}, "0000753308",
                                 fetch_facts=lambda c: calls.append(c) or None, registrants=lambda c, a: many)
    assert len(calls) == sec.MAX_COREG_FETCHES


def facts_with(entries_10k, entries_10q, tag="Revenues"):
    def mk(rows):
        return [{"start": s, "end": e, "val": v, "accn": a, "fy": fy, "fp": fp, "form": f, "filed": fd}
                for s, e, v, a, fy, fp, f, fd in rows]
    return {"cik": 1, "facts": {"us-gaap": {tag: {"units": {"USD": mk(entries_10k + entries_10q)}}}}}


def test_year_label_convention_is_taken_from_the_companys_own_10k():
    """A January year end labelled by the year it starts in (FY2025 ends 2026-01-31)."""
    f = facts_with(
        [("2025-02-01", "2026-01-31", 400, "a1", 2025, "FY", "10-K", "2026-03-20")],
        [("2026-02-01", "2026-05-02", 90, "a2", 2026, "FY", "10-Q", "2026-06-05")])        # fp wrongly "FY"
    r = {x["period_end_date"]: x for x in sec.parse_financials(f, "1", 1, "X")}
    assert r["2026-05-02"]["period"] == "2026-Q1" and r["2026-05-02"]["fiscal_year"] == 2026
    assert r["2026-01-31"]["period"] == "2025-FY"


def test_a_period_lost_to_a_label_collision_is_logged_and_reported(caplog):
    f = facts_with([], [("2025-01-01", "2025-03-31", 80, "a1", 2025, "Q1", "10-Q", "2025-05-01"),
                        ("2026-01-01", "2026-03-31", 90, "a2", 2025, "Q1", "10-Q", "2026-05-01")])   # no 10-K: no fix possible
    with caplog.at_level("WARNING"):
        rs = sec.parse_financials(f, "1", 1, "X")
    assert periods(rs) == ["2025-Q1"]
    assert f["_dropped_periods"] == [{"period_end_date": "2026-03-31", "label": "2025-Q1", "kept": "2025-03-31"}]
    assert "dropped" in caplog.text


def test_ttwo_december_quarter_mislabelled_q2_by_sec_gets_its_own_label():
    """The one TTWO row whose label changes (M9). Take-Two's FY ends 31 March. SEC's companyfacts has the
    quarter ended 2021-12-31 (10-Q filed 2022-02-08) as fy 2022 / fp Q2, the same label as the quarter ended
    2021-09-30 (filed 2021-11-04). Before: whichever came first kept '2022-Q2' and the 2021-12-31 quarter was
    DROPPED. Now: 2021-09-30 keeps '2022-Q2' and 2021-12-31 becomes '2022-Q3' (December is 9 months after a March
    year end), so a previously dropped quarter appears; it falls inside the newest-20 window as the oldest row."""
    f = facts_with(
        [("2021-04-01", "2022-03-31", 3500, "k", 2022, "FY", "10-K", "2022-05-17")],
        [("2021-07-01", "2021-09-30", 800, "q2", 2022, "Q2", "10-Q", "2021-11-04"),
         ("2021-10-01", "2021-12-31", 900, "q3", 2022, "Q2", "10-Q", "2022-02-08")])
    r = {x["period_end_date"]: x["period"] for x in sec.parse_financials(f, "1", 1, "TTWO")}
    assert r == {"2022-03-31": "2022-FY", "2021-09-30": "2022-Q2", "2021-12-31": "2022-Q3"}
