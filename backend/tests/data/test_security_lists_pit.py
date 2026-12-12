"""Point-in-time reads, validation flags, stored ingestion and the output records.

Core property: a read at ``as_of`` uses only rows with ``available_at <= as_of``,
where ``available_at`` is the list's publication estimate.  Deleting everything
published after T leaves every read at or before T unchanged, and OpenFIGI
answers (fetched today) never change which securities a past read returns.
"""
from __future__ import annotations

from datetime import datetime, timezone

import pandas as pd
import pytest

import identifier_fakes as fk
from data.config import FreeDataConfig
from data.ingestion import security_lists as sl
from data.providers.identifiers import openfigi as of
from data.providers.identifiers import records as rec
from data.providers.identifiers import sec_13f_list as L
from data.providers.identifiers import sec_delisting as sd
from data.providers.identifiers import sec_ftd as ftd
from data.providers.identifiers import validation as v
from data.providers.identifiers.sec_download import SECDownloader
from test_openfigi_provider import FakeSession, row

FETCHED = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)


def frame(rows, year, qtr, run_date):
    parsed, _ = L.parse_txt(fk.txt_list(rows))
    return L.build_frame(parsed, year=year, qtr=qtr, run_date=pd.Timestamp(run_date) if run_date else None,
                         source_format="txt", source_url="fixture", publication_lag_days=7, fallback_lag_days=30)


@pytest.fixture
def obs():
    """2019q4 (public 2020-01-10) and 2020q1 (public 2020-04-09)."""
    return pd.concat([frame(fk.Q1_ROWS, 2019, 4, "2020-01-03"), frame(fk.Q2_ROWS, 2020, 1, "2020-04-02")],
                     ignore_index=True)


def mappings(cusips, answers=None, when=FETCHED):
    p = of.OpenFIGIProvider(api_key="", session=FakeSession(answers or {}), now=lambda: when, sleep=lambda s: None)
    return p.map_cusips(cusips)


# -- as-of reads -----------------------------------------------------------------

def test_nothing_is_knowable_before_the_first_list_is_published(obs):
    # 2019-12-31 is the quarter end the first list describes; the list came out later.
    for day in ("2019-12-15", "2019-12-31", "2020-01-03", "2020-01-09"):
        assert sl.list_as_of(obs, day).empty
        assert sl.listed_as_of(obs, day).empty
        assert sl.ever_listed_as_of(obs, day).empty


def test_list_becomes_visible_on_its_available_at_date(obs):
    assert set(sl.list_as_of(obs, "2020-01-10")["quarter"]) == {"2019q4"}
    # the 2020q1 list describes 2020-03-31 but is not usable on that day, nor on its run date
    assert set(sl.list_as_of(obs, "2020-03-31")["quarter"]) == {"2019q4"}
    assert set(sl.list_as_of(obs, "2020-04-02")["quarter"]) == {"2019q4"}
    assert set(sl.list_as_of(obs, "2020-04-08 23:59")["quarter"]) == {"2019q4"}
    assert set(sl.list_as_of(obs, "2020-04-09")["quarter"]) == {"2020q1"}
    aware = pd.Timestamp("2020-04-09 03:00", tz="UTC")              # still 2020-04-08 on the US Eastern clock
    assert set(sl.list_as_of(obs, aware)["quarter"]) == {"2019q4"}


def test_listed_as_of_membership(obs):
    jan = sl.listed_as_of(obs, "2020-02-01")
    assert set(jan["cusip"]) == {fk.ALPHA, fk.BETA, fk.GAMMA_ADR, fk.CINS, fk.BAD}     # options and the note left out
    apr = sl.listed_as_of(obs, "2020-05-01")
    assert set(apr["cusip"]) == {fk.ALPHA, fk.GAMMA_ADR, fk.CINS, fk.NEWCO}            # BETA deleted, NEWCO added
    assert fk.BETA in set(sl.listed_as_of(obs, "2020-05-01", include_deleted=True)["cusip"])
    assert len(sl.listed_as_of(obs, "2020-02-01", classes=None)) == len(fk.Q1_ROWS)
    # the security deleted later is still there for a past date: no survivorship filter
    assert fk.BETA in set(jan["cusip"]) and fk.NEWCO not in set(jan["cusip"])


def test_no_lookahead_future_lists_do_not_change_past_reads(obs):
    cutoff = pd.Timestamp("2020-04-08")
    truncated = obs[obs["available_at"] <= cutoff]
    future = frame([(fk.ALPHA, "ALPHA RENAMED INC", "COM"), (fk.cusip("00900J10"), "LATER CO", "COM", "ADDED")],
                   2020, 2, "2020-07-02")
    extended = pd.concat([obs, future], ignore_index=True)
    for day in ("2020-01-10", "2020-02-14", "2020-03-31", "2020-04-08"):
        for data in (obs, extended):
            pd.testing.assert_frame_equal(sl.listed_as_of(data, day), sl.listed_as_of(truncated, day))
            pd.testing.assert_frame_equal(sl.ever_listed_as_of(data, day), sl.ever_listed_as_of(truncated, day))
    # and the future does show up once it is public
    assert "ALPHA RENAMED INC" in set(sl.listed_as_of(extended, "2020-07-09")["issuer_name"])


def test_quarter_end_is_not_used_as_availability(obs):
    # Shift every list's publication by a year: reads must follow available_at, not quarter_end.
    late = obs.assign(available_at=obs["available_at"] + pd.Timedelta(days=365))
    assert sl.list_as_of(late, "2020-06-30").empty
    assert set(sl.list_as_of(late, "2021-01-09")["quarter"]) == {"2019q4"}


def test_ever_listed_keeps_deleted_securities_and_their_history(obs):
    h = sl.ever_listed_as_of(obs, "2020-05-01").set_index("cusip")
    assert list(h.reset_index().columns) == v.HISTORY_COLUMNS
    assert h.loc[fk.BETA, ["first_quarter", "last_quarter", "deleted_quarter", "last_status"]].tolist() == [
        "2019q4", "2020q1", "2020q1", "DELETED"]
    assert h.loc[fk.DELTA_NOTE, "last_quarter"] == "2019q4"        # dropped without a DELETED row: still known
    assert h.loc[fk.NEWCO, "first_available_at"] == pd.Timestamp("2020-04-09")
    assert h.loc[fk.ALPHA, "n_quarters"] == 2
    assert h.loc[fk.BAD, "history_flags"] == "bad_check_digit" and not h.loc[fk.BAD, "is_mappable"]
    # at an earlier date the deletion is not known yet
    early = sl.ever_listed_as_of(obs, "2020-02-01").set_index("cusip")
    assert early.loc[fk.BETA, "deleted_quarter"] == "" and fk.NEWCO not in early.index


# -- OpenFIGI is identity, not history -------------------------------------------

def test_mappings_fetched_today_are_not_knowledge_about_the_past(obs):
    m = mappings([fk.ALPHA, fk.BETA], {fk.ALPHA: {"data": [row("BBG000000001", "ALPH")]}})
    assert sl.mappings_as_of(m, "2020-05-01").empty
    assert sl.mappings_as_of(m, "2026-12-02 11:59").empty
    assert len(sl.mappings_as_of(m, "2026-12-03")) == 2


def test_identity_join_never_changes_membership(obs):
    answers = {fk.ALPHA: {"data": [row("BBG000000001", "ALPH")]},
               fk.GAMMA_ADR: {"data": [row("BBG000000002", "G1"), row("BBG000000003", "G2")]}}
    m = mappings([fk.ALPHA, fk.GAMMA_ADR, fk.BETA, fk.BAD], answers)
    for day in ("2020-02-01", "2020-05-01"):
        plain = sl.listed_as_of(obs, day)
        joined = sl.listed_as_of(obs, day, mappings=m)
        assert joined["cusip"].tolist() == plain["cusip"].tolist()            # same rows, same order
        pd.testing.assert_frame_equal(joined[plain.columns], plain)
    j = sl.listed_as_of(obs, "2020-02-01", mappings=m).set_index("cusip")
    assert j.loc[fk.ALPHA, ["mapping_status", "figi"]].tolist() == ["mapped", "BBG000000001"]
    assert j.loc[fk.GAMMA_ADR, "mapping_status"] == "ambiguous" and pd.isna(j.loc[fk.GAMMA_ADR, "figi"])
    assert j.loc[fk.BETA, "mapping_status"] == "unmapped"                    # unmapped stays in the universe
    assert j.loc[fk.BAD, "mapping_status"] == "invalid_identifier"
    assert j.loc[fk.CINS, "mapping_status"] == "not_requested"
    assert j.loc[fk.ALPHA, "identity_fetched_at"] == pd.Timestamp("2026-12-02 12:00")


def test_non_pit_columns_are_opt_in(obs):
    m = mappings([fk.ALPHA], {fk.ALPHA: {"data": [row("BBG000000001", "ALPH")]}})
    default = sl.listed_as_of(obs, "2020-02-01", mappings=m)
    assert not set(of.NON_PIT_COLUMNS) & set(default.columns)
    assert not [c for c in default.columns if "ticker" in c]
    opted = sl.listed_as_of(obs, "2020-02-01", mappings=m, include_non_pit=True).set_index("cusip")
    assert opted.loc[fk.ALPHA, "openfigi_ticker"] == "ALPH"


# -- validation ------------------------------------------------------------------

def test_name_similarity():
    assert v.name_similarity("ALPHA WIDGETS INC", "Alpha Widgets, Inc.") == 1.0
    assert v.name_similarity("ACT II GLOBAL ACQUISITION CO", "WHOLE EARTH BRANDS INC") == 0.0
    assert 0 < v.name_similarity("DEUTSCHE BANK AG", "DEUTSCHE BK AG") < 1


def test_history_flags_rename_reuse_gap_and_relisting():
    reused = fk.cusip("01000K10")
    renamed = fk.cusip("01100L10")
    gap = fk.cusip("01200M10")
    back = fk.cusip("01300N10")
    rebrand = fk.cusip("01400P10")         # FACEBOOK -> META: no common word, listed throughout
    later = fk.cusip("01500Q10")           # a new name after the CUSIP was absent from a list
    q1 = frame([(reused, "OLD MINING CORP", "COM"), (renamed, "DEUTSCHE BANK AG", "COM"), (gap, "GAP CO", "COM"),
                (back, "BACK INC", "COM", "DELETED"), (rebrand, "FACEBOOK FIXTURE INC", "CL A"),
                (later, "FADING THINGS CORP", "COM")], 2019, 1, "2019-04-02")
    q2 = frame([(reused, "OLD MINING CORP", "COM"), (renamed, "DEUTSCHE BK AG", "COM"),
                (rebrand, "METAVERSE PLATFORMS INC", "CL A")], 2019, 2, "2019-07-02")
    q3 = frame([(reused, "BRIGHT SOFTWARE INC", "COM", "ADDED"), (renamed, "DEUTSCHE BK AG", "COM"),
                (gap, "GAP CO", "COM"), (back, "BACK INC", "COM", "ADDED"),
                (rebrand, "METAVERSE PLATFORMS INC", "CL A"), (later, "SHINY NEW LABS INC", "COM")],
               2019, 3, "2019-10-02")
    h = v.cusip_history(pd.concat([q1, q2, q3])).set_index("cusip")
    # a name with no common word on a row the list marks ADDED: the CUSIP was retired and given out again
    assert h.loc[reused, "history_flags"] == "issuer_name_changed;possible_cusip_reuse"
    assert h.loc[reused, "min_name_similarity"] == 0.0 and h.loc[reused, "n_issuer_names"] == 2
    assert h.loc[later, "history_flags"] == "issuer_name_changed;possible_cusip_reuse;reappeared_after_gap"
    # a rename while listed on every list in between is the same security (FB -> META)
    assert h.loc[rebrand, "history_flags"] == "issuer_name_changed;issuer_renamed_unrelated_words"
    assert h.loc[rebrand, "min_name_similarity"] == 0.0
    assert h.loc[renamed, "history_flags"] == "issuer_name_changed"
    assert h.loc[gap, "history_flags"] == "reappeared_after_gap"
    assert set(h.loc[back, "history_flags"].split(";")) == {"reappeared_after_gap", "relisted_after_deletion"}
    # the reuse is not visible before the list that shows it is public
    early = sl.ever_listed_as_of(pd.concat([q1, q2, q3]), "2019-10-08").set_index("cusip")
    assert early.loc[reused, "history_flags"] == ""
    assert v.cusip_history(q1.iloc[0:0]).empty


def test_option_rows_are_flagged_not_treated_as_bad_cusips(obs):
    h = v.cusip_history(obs)
    opts = h[h["security_class"].isin(["option_call", "option_put"])]
    assert len(opts) == 2 and set(opts["history_flags"]) == {"option_pseudo_cusip"}


def test_validate_mappings_flags_conflicts_without_changing_status(obs):
    other = fk.cusip("01400P10")
    answers = {
        fk.ALPHA: {"data": [row("BBG000000001", "ALPH", name="ALPHA WIDGETS INC")]},
        fk.BETA: {"data": [row("BBG000000001", "ALPH", name="ALPHA WIDGETS INC")]},      # same FIGI, other CUSIP
        fk.GAMMA_ADR: {"data": [row("BBG000000005", "SAME", share_class="BBG001S000G1", name="GAMMA PLC")]},
        fk.CINS: {"data": [row("BBG000000006", "SAME", share_class="BBG001S000E1", name="EPSILON LTD")]},
        fk.NEWCO: {"data": [row("BBG000000007", "NEW", share_class="BBG001S000N1", name="TOTALLY DIFFERENT PLC")]},
        other: {"data": [row("BBG000000008", "A"), row("BBG000000009", "B")]},
    }
    m = mappings(list(answers), answers)
    out = v.validate_mappings(m, obs[["cusip", "issuer_name"]]).set_index("cusip")
    assert out["mapping_status"].tolist() == m["mapping_status"].tolist()
    assert out.loc[fk.ALPHA, "mapping_flags"] == "figi_shared_by_cusips"
    # BETA reaches ALPHA's FIGI and OpenFIGI's name shares no word with the SEC name: both are reported
    assert out.loc[fk.BETA, "mapping_flags"] == "figi_shared_by_cusips;name_differs_from_sec"
    assert out.loc[fk.GAMMA_ADR, "mapping_flags"] == "ticker_shared_by_figis"
    assert out.loc[fk.CINS, "mapping_flags"] == "ticker_shared_by_figis"
    assert out.loc[fk.NEWCO, "mapping_flags"] == "name_differs_from_sec"
    assert out.loc[other, "mapping_flags"] == "" and out.loc[other, "mapping_status"] == "ambiguous"
    assert len(out) == len(m)
    assert v.validate_mappings(m.iloc[0:0])["mapping_flags"].tolist() == []


# -- stored ingestion ------------------------------------------------------------

@pytest.fixture
def ingestion(tmp_path):
    pytest.importorskip("pdfplumber")
    cfg = FreeDataConfig(raw_sec_13f_lists=str(tmp_path / "raw/13f"), raw_openfigi=str(tmp_path / "raw/figi"),
                         security_lists_dir=str(tmp_path / "out"))
    fake = fk.FakeSEC(fk.sec_routes())
    lists = L.SEC13FListProvider(downloader=SECDownloader("agent", cfg.raw_sec_13f_lists, fetch=fake))
    session = FakeSession({fk.ALPHA: {"data": [row("BBG000000001", "ALPH")]}})
    figi = of.OpenFIGIProvider(cache_dir=cfg.raw_openfigi, api_key="", session=session, now=lambda: FETCHED,
                               sleep=lambda s: None)
    return sl.SecurityListIngestion(cfg, lists, figi), fake, session


def test_ingest_stores_lists_and_is_resumable(ingestion):
    ing, fake, _ = ingestion
    summary = ing.ingest_13f_lists(start="2019q4")
    assert summary == {"stored": ["2019q4", "2020q1"], "skipped": [], "failed": {}, "parked": {}, "redone": [],
                       "resolved": {}}
    stored = ing.load_13f_lists()
    assert list(stored.columns) == L.LIST_COLUMNS and len(stored) == len(fk.Q1_ROWS) + len(fk.Q2_ROWS)
    manifest = ing._manifest()
    assert {k: v for k, v in manifest["2019q4"].items() if k != "content_sha256"} == {
        "status": "done", "rows": 8, "format": "pdf", "available_at": "2020-01-10",
        "available_at_basis": "run_date_plus_lag", "added": 0, "deleted": 0}
    assert len(manifest["2019q4"]["content_sha256"]) == 64 and len(manifest["2020q1"]["txt_sha256"]) == 64
    assert manifest["2020q1"]["deleted"] == 1 and manifest["2020q1"]["added"] == 1
    n = len(fake.calls)
    assert ing.ingest_13f_lists(start="2019q4") == {"stored": [], "skipped": ["2019q4", "2020q1"], "failed": {},
                                                       "parked": {}, "redone": [], "resolved": {}}
    assert len(fake.calls) == n                                  # nothing fetched again


def test_a_failing_quarter_is_recorded_and_the_run_continues(ingestion):
    ing, fake, _ = ingestion
    del fake.routes[fk.BASE + "/divisions/investment/13f/13flist2019q4.pdf"]
    summary = ing.ingest_13f_lists()
    assert summary["stored"] == ["2004q1", "2020q1"] and list(summary["failed"]) == ["2019q4"]
    assert ing._manifest()["2019q4"]["status"] == "failed"
    assert "2003q4" not in summary["failed"]                     # scans are not attempted


def test_map_identifiers_sends_only_mappable_unanswered_cusips(ingestion):
    ing, _, session = ingestion
    ing.ingest_13f_lists(start="2019q4")
    out = ing.map_identifiers(as_of="2020-02-01")
    sent = [j["idValue"] for r in session.requests for j in r["jobs"]]
    # public by 2020-02-01, real CUSIPs of mappable classes: no options, no note, no bad check digit, no NEWCO
    assert sorted(sent) == sorted([fk.ALPHA, fk.BETA, fk.GAMMA_ADR, fk.CINS])
    assert out["status"] == {"unmapped": 3, "mapped": 1} and out["requests_sent"] == 1

    out2 = ing.map_identifiers()                                  # all stored lists: only NEWCO is new
    assert [j["idValue"] for j in session.requests[-1]["jobs"]] == [fk.NEWCO]
    assert out2["requested"] == 1 and out2["stored"] == 5
    assert ing.map_identifiers()["requested"] == 0

    listed = ing.listed_as_of("2020-02-01").set_index("cusip")
    assert listed.loc[fk.ALPHA, "figi"] == "BBG000000001"
    assert listed.loc[fk.BAD, "mapping_status"] == "not_requested"
    report = ing.coverage("2020-05-01")
    assert report["lists"] == 2 and report["cusips_ever_listed"] == 9 and report["mappable_cusips"] == 6
    assert report["mapping_status"] == {"unmapped": 4, "mapped": 1, "not_requested": 1}


def test_config_fields_are_additive_and_hold_no_secret():
    cfg = FreeDataConfig()
    assert cfg.sec_13f_publication_lag_days == 7 and cfg.sec_13f_fallback_lag_days == 30
    assert cfg.openfigi_exch_code == "US"
    assert not [f for f in cfg.__dataclass_fields__ if "key" in f.lower() or "secret" in f.lower()]


# -- fails-to-deliver observations -----------------------------------------------

def test_ftd_index_and_schedule():
    html = ('<a href="/files/data/fails-deliver-data/cnsfails202611a.zip">x</a>'
            '<a href="/files/data/frequently-requested-foia-document-fails-deliver-data/cnsfails201001b.zip">x</a>'
            '<a href="/files/data/frequently-requested-foia-document-fails-deliver-data/cnsp_sec_fails_2004q4.zip">x</a>')
    refs = ftd.parse_ftd_index(html)
    assert list(refs) == ["2004q4", "201001b", "202611a"]
    assert refs["202611a"].scheduled == pd.Timestamp("2026-11-30")          # first half: end of the month
    assert refs["201001b"].scheduled == pd.Timestamp("2010-02-15")          # second half: 15th of the next month
    assert refs["2004q4"].url.startswith("https://www.sec.gov/files/data/frequently-requested")


def test_ftd_index_reads_reuploaded_files_with_a_suffix():
    # The real page links two half months as "<name>_0.zip" (seen 2026-12-11).
    html = ('<a href="/files/data/fails-deliver-data/cnsfails201910a_0.zip">x</a>'
            '<a href="/files/data/fails-deliver-data/cnsfails201910b.zip">x</a>'
            '<a href="/files/data/other/fails-deliver-data/cnsfails202308b_0.zip">x</a>')
    refs = ftd.parse_ftd_index(html)
    assert list(refs) == ["201910a", "201910b", "202308b"]
    assert refs["201910a"].url.endswith("/cnsfails201910a_0.zip")
    assert refs["202308b"].scheduled == pd.Timestamp("2023-09-15")


def test_ftd_rows_and_availability():
    reuse_a, reuse_b = fk.cusip("02000Q10"), fk.cusip("02100R10")
    z = fk.ftd_zip({"cnsfails201001a.txt": ((2010, 1, 21), [
        f"20100104|{fk.ALPHA}|ALPH|5544|ALPHA WIDGETS INC|53.30",
        f"20100105|{fk.ALPHA}|ALPH|100|ALPHA WIDGETS INC|53.10",
        f"20100104|{reuse_a}|ZZZ|10|OLD ZED CO|1.00",
        f"20100112|{reuse_b}|ZZZ|10|NEW ZED INC|.",
        f"20100104|{fk.BAD}|BRK|10|PIPE|IN|NAME|2.00",
    ])})
    rows, newest = ftd.parse_ftd_zip(z)
    assert len(rows) == 5 and newest == pd.Timestamp("2010-01-21")
    assert pd.isna(rows.loc[rows["cusip"] == reuse_b, "price"]).all()
    assert rows.loc[rows["cusip"] == fk.BAD, "description"].item() == "PIPE|IN|NAME"
    ref = ftd.FtdRef("201001a", "u", pd.Timestamp("2010-01-31"))
    sym = ftd.symbol_observations(rows, ref, newest, lag_days=5)
    assert list(sym.columns) == ftd.SYMBOL_COLUMNS and len(sym) == 4
    a = sym.set_index("cusip").loc[fk.ALPHA]
    assert (a["symbol"], a["n_days"]) == ("ALPH", 2)
    assert (a["first_settlement_date"], a["last_settlement_date"]) == (pd.Timestamp("2010-01-04"), pd.Timestamp("2010-01-05"))
    assert a["available_at"] == pd.Timestamp("2010-02-05") and a["available_at_basis"] == "page_schedule_plus_lag"
    assert (sym["available_at"] > sym["last_settlement_date"]).all()
    assert sym.set_index("cusip").loc[fk.BAD, "cusip_check"] == "bad_check_digit"

    # a FOIA archive released years later is knowable from its file date, not from the quarter it covers
    old = ftd.symbol_observations(rows, ftd.FtdRef("2004q4", "u", pd.Timestamp("2004-12-31")),
                                  pd.Timestamp("2008-03-14"), lag_days=5)
    assert set(old["available_at"]) == {pd.Timestamp("2008-03-19")}
    assert set(old["available_at_basis"]) == {"zip_file_date_plus_lag"}

    reuse = v.ticker_reuse(sym)
    assert reuse["symbol"].tolist() == ["ZZZ", "ZZZ"] and reuse["cusip"].tolist() == [reuse_a, reuse_b]
    assert v.ticker_reuse(sym[sym["symbol"] == "ALPH"]).empty


def test_ftd_provider_caches(tmp_path):
    z = fk.ftd_zip({"cnsfails201001a.txt": ((2010, 1, 21), [f"20100104|{fk.ALPHA}|ALPH|1|ALPHA WIDGETS INC|1.00"])})
    page = b'<a href="/files/data/x/cnsfails201001a.zip">a</a>'
    fake = fk.FakeSEC({ftd.PAGE_URL: page, "https://www.sec.gov/files/data/x/cnsfails201001a.zip": z})
    p = ftd.SECFailsToDeliverProvider(downloader=SECDownloader("agent", str(tmp_path), fetch=fake))
    assert p.list_periods() == ["201001a"]
    first = p.fetch_symbols("201001a")
    p2 = ftd.SECFailsToDeliverProvider(downloader=SECDownloader("agent", str(tmp_path), fetch=fk.FakeSEC({})))
    pd.testing.assert_frame_equal(first, p2.fetch_symbols("201001a"))


# -- delisting notices -----------------------------------------------------------

# Layout of EDGAR full-index form.idx; entity names and numbers invented.
FORM_IDX = """Description:           Master Index of EDGAR Dissemination Feed by Form Type
Last Data Received:    December 31, 2008

Form Type   Company Name                                                  CIK         Date Filed  File Name
---------------------------------------------------------------------------------------------------------------------------------------------
10-K             ALPHA WIDGETS INC                                             1000001     2008-11-03  edgar/data/1000001/0001000001-08-000010.txt
25               BETA HOLDINGS CORP                                            1000002     2008-10-24  edgar/data/1000002/0001193125-08-000015.txt
25-NSE           ALPHA WIDGETS INC                                             1000001     2008-12-08  edgar/data/1000001/0000900001-08-000526.txt
25-NSE           EXAMPLE STOCK EXCHANGE INC                                    900001      2008-12-08  edgar/data/900001/0000900001-08-000526.txt
25-NSE/A         GAMMA PLC                                                     1000003     2008-12-09  edgar/data/1000003/0000900001-08-000530.txt
15-12G           BETA HOLDINGS CORP                                            1000002     2008-11-05  edgar/data/1000002/0001000002-08-000020.txt
NT 10-K          DELTA INC                                                     1000004     2008-12-30  edgar/data/1000004/0001000004-08-000030.txt
"""


def test_parse_form_index_roles_and_availability():
    import gzip

    df = sd.parse_form_index(gzip.compress(FORM_IDX.encode()))
    assert list(df.columns) == sd.FORM_COLUMNS
    assert df["form"].tolist() == ["25", "25-NSE", "25-NSE", "25-NSE/A"]            # 10-K, NT 10-K, 15 left out
    nse = df[df["accession"] == "0000900001-08-000526"].set_index("cik")
    assert nse.loc["0001000001", "role"] == "issuer" and nse.loc["0000900001", "role"] == "filer"
    assert nse.loc["0001000001", "filer_cik"] == "0000900001"
    assert df.loc[df["form"] == "25", "role"].item() == "issuer"                    # agent-filed, one index row
    assert (df["available_at"] == df["date_filed"] + pd.Timedelta(days=1)).all()
    both = sd.parse_form_index(FORM_IDX, sd.DELISTING_FORMS + sd.DEREGISTRATION_FORMS)
    assert "15-12G" in set(both["form"]) and len(both) == 5


def test_delisting_provider_caches_by_quarter(tmp_path):
    fake = fk.FakeSEC({sd.form_index_url(2008, 4): FORM_IDX.encode()})
    p = sd.SECDelistingNoticeProvider(downloader=SECDownloader("agent", str(tmp_path), fetch=fake))
    assert len(p.fetch_quarter(2008, 4)) == 5 and len(p.fetch_quarter(2008, 4)) == 5
    assert fake.calls == ["https://www.sec.gov/Archives/edgar/full-index/2008/QTR4/form.gz"]
    assert (tmp_path / "form_2008q4.gz").exists()


# -- output records --------------------------------------------------------------

def test_mapping_records_from_lists_and_openfigi(obs):
    recs = {r.id_value: r for r in rec.mapping_records_from_13f_list(sl.ever_listed_as_of(obs, "2020-05-01"))}
    a = recs[fk.ALPHA]
    assert (a.id_type, a.source, a.pit_safe, a.validation_status) == ("CUSIP", "sec_13f_list", True, "ok")
    assert a.knowable_at == pd.Timestamp("2020-01-10")
    assert (a.valid_from, a.valid_to) == (pd.Timestamp("2019-12-15"), pd.Timestamp("2020-03-15"))
    assert a.attributes["issuer_name"] == "ALPHA WIDGETS INC" and a.attributes["security_class"] == "equity"
    assert recs[fk.CINS].id_type == "CINS"
    assert recs[fk.BAD].validation_status == "bad_check_digit" and recs[fk.BAD].flags == "bad_check_digit"
    assert recs[fk.BETA].attributes["deleted_quarter"] == "2020q1"

    m = v.validate_mappings(mappings([fk.ALPHA, fk.BETA, fk.BAD], {fk.ALPHA: {"data": [row("BBG000000001", "ALPH")]}}))
    figi = {r.id_value: r for r in rec.mapping_records_from_openfigi(m)}
    f = figi[fk.ALPHA]
    assert (f.source, f.pit_safe, f.validation_status) == ("openfigi", False, "mapped")
    assert f.knowable_at == pd.Timestamp("2026-12-02 12:00") and f.valid_from is None and f.valid_to is None
    assert f.attributes["figi"] == "BBG000000001" and f.attributes["latest_ticker"] == "ALPH"
    assert figi[fk.BETA].validation_status == "unmapped" and figi[fk.BETA].attributes["figi"] is None
    assert figi[fk.BAD].validation_status == "invalid_identifier" and figi[fk.BAD].knowable_at is None
    assert set(f.to_dict()) == {"id_type", "id_value", "source", "knowable_at", "pit_safe", "validation_status",
                                "validation_reason", "valid_from", "valid_to", "attributes", "flags"}


def test_delisting_evidence_records(obs):
    ev = rec.delisting_evidence_from_13f_list(obs)
    assert len(ev) == 1
    e = ev[0]
    assert (e.event, e.source, e.id_type, e.id_value, e.reference) == (
        "sec_13f_list_deleted", "sec_13f_list", "CUSIP", fk.BETA, "2020q1")
    assert e.knowable_at == pd.Timestamp("2020-04-09") and e.event_date == pd.Timestamp("2020-03-15")
    assert e.knowable_at > e.event_date

    forms = rec.delisting_evidence_from_form_index(sd.parse_form_index(FORM_IDX))
    assert [(x.event, x.id_value) for x in forms] == [("form_25", "0001000002"), ("form_25_nse", "0001000001"),
                                                      ("form_25_nse_a", "0001000003")]      # exchange row left out
    n = forms[1]
    assert (n.id_type, n.reference, n.attributes["filed_by_cik"]) == ("CIK", "0000900001-08-000526", "0000900001")
    assert n.event_date == pd.Timestamp("2008-12-08") and n.knowable_at == pd.Timestamp("2008-12-09")
    assert not hasattr(n, "status")


def test_ftd_mapping_records():
    z = fk.ftd_zip({"a.txt": ((2010, 1, 21), [f"20100104|{fk.ALPHA}|ALPH|1|ALPHA WIDGETS INC|1.00"])})
    rows, newest = ftd.parse_ftd_zip(z)
    sym = ftd.symbol_observations(rows, ftd.FtdRef("201001a", "u", pd.Timestamp("2010-01-31")), newest)
    r = rec.mapping_records_from_ftd(sym)[0]
    assert (r.id_type, r.id_value, r.source, r.pit_safe) == ("CUSIP", fk.ALPHA, "sec_ftd", True)
    assert r.attributes["ticker"] == "ALPH" and r.knowable_at == pd.Timestamp("2010-02-05")
    assert (r.valid_from, r.valid_to) == (pd.Timestamp("2010-01-04"), pd.Timestamp("2010-01-04"))
