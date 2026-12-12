"""A 13(f) TXT link that serves ANOTHER quarter's file (seen on the real index: the 2025q3 TXT is
byte-identical to the 2025q1 TXT) must never be stored as that quarter's list.

Invented rows only (private-use CUSIPs 990xxx); the files follow the real layouts (80-column TXT,
the PDF page geometry of the database-generated lists). No network: SEC is a dict of URL -> bytes.
"""
from __future__ import annotations

import json
from datetime import date

import pandas as pd
import pytest
from sqlalchemy import create_engine

import identifier_fakes as fk
from app.models.security_master import SecurityIdentifierMapping
from data.backfill.config import BackfillConfig
from data.backfill.models import DONE, PARKED, BackfillUnit
from data.backfill.plan import PlanStore
from data.backfill.stages import BackfillContext, SecListsStage, correct_restated_history
from data.config import FreeDataConfig
from data.ingestion import security_lists as sl
from data.providers.identifiers import sec_13f_list as L
from data.providers.identifiers.sec_download import SECDownloader
from data.research_db.schema import create_research_schema
from data.research_db.session import ResearchSessionFactory
from data.security_master.identifiers import IdentifierMapping, IdentifierType, ValidationStatus
from data.security_master.registry import SecurityRegistry

pytest.importorskip("pdfplumber")

UA = "Backfill Tests tests@quanttrade.test"
SEC = "https://www.sec.gov"
A, B, C, D = (fk.cusip(b) for b in ("99080010", "99080020", "99080030", "99080040"))
Q1 = [(A, "ALPHA FIXTURE INC", "COM"), (B, "BRAVO FIXTURE CORP", "COM")]
Q2 = Q1 + [(C, "CHARLIE FIXTURE CO", "COM", "ADDED")]
Q3 = [(A, "ALPHA FIXTURE INC", "COM"), (C, "CHARLIE FIXTURE CO", "COM"), (D, "DELTA FIXTURE INC", "COM", "ADDED"),
      (B, "BRAVO FIXTURE CORP", "COM", "DELETED")]
RUN = {1: "4/2/2025", 2: "7/2/2025", 3: "10/2/2025"}


def routes(*, q3_txt=None, q3_pdf="own", order=("2025q1", "2025q2", "2025q3"), q1_pdf=True, q2_rows=None):
    """The 2025q3 TXT link serves the 2025q1 file (byte-identical), as on the real page.
    ``q1_pdf=False``: SEC links no PDF for 2025q1 (as on the real page)."""
    rows = {1: Q1, 2: q2_rows or Q2, 3: Q3}
    links = []
    out = {}
    for q in order:
        n = int(q[-1])
        txt = f"/files/investment/13flist{q}{'-txt' if n == 3 else ''}.txt"
        pdf = f"/files/investment/13flist{q}.pdf"
        links.append((txt, "TXT"))
        out[SEC + txt] = fk.txt_list(Q1 if n == 3 and q3_txt is None else (q3_txt or rows[n]))
        if n != 1 or q1_pdf:
            links.append((pdf, "PDF"))
            out[SEC + pdf] = fk.pdf_list(rows[n], 2025, n, RUN[n])
    if q3_pdf == "other_quarter":
        out[SEC + "/files/investment/13flist2025q3.pdf"] = fk.pdf_list(Q2, 2025, 2, RUN[2])
    elif q3_pdf == "no_header":
        out[SEC + "/files/investment/13flist2025q3.pdf"] = fk._pdf([[(100, 700, "no run header here")]])
    out[L.INDEX_URL] = fk.index_html(links)
    return out


def ingestion(tmp_path, sec_routes):
    free = FreeDataConfig(raw_sec_13f_lists=str(tmp_path / "raw"), security_lists_dir=str(tmp_path / "lists"))
    sec = fk.FakeSEC(sec_routes)
    prov = L.SEC13FListProvider(downloader=SECDownloader(UA, free.raw_sec_13f_lists, fetch=sec))
    return sl.SecurityListIngestion(free, prov), sec


def stored(ing, q):
    f = pd.read_parquet(ing._list_path(q))
    return f["source_format"].iloc[0], sorted(f["cusip"])


def test_the_duplicate_txt_is_detected_and_both_quarters_are_read_from_their_own_pdf(tmp_path):
    ing, _ = ingestion(tmp_path, routes())
    summary = ing.ingest_13f_lists("2025q1", "2025q3")
    assert summary["parked"] == {} and summary["failed"] == {}
    # 2025q3's TXT is 2025q1's file: neither TXT can say which quarter it is, so both use their PDF
    assert stored(ing, "2025q3") == ("pdf", sorted([A, C, D, B]))
    assert stored(ing, "2025q1") == ("pdf", sorted([A, B]))
    assert stored(ing, "2025q2") == ("txt", sorted([A, B, C]))
    ev = json.loads((tmp_path / "lists/manifest.json").read_text())["2025q3"]["txt_rejected"]
    assert ev["reason"] == "txt_duplicates_other_quarter" and ev["duplicate_of"] == {"2025q1": "txt_bytes"}
    assert ev["txt_url"].endswith("13flist2025q3-txt.txt") and ev["duplicate_urls"]["2025q1"].endswith("2025q1.txt")
    assert ev["txt_sha256"] == ev["duplicate_txt_sha256"]["2025q1"] and ev["pdf_sha256"]
    assert "2025q1" in summary["redone"]


def test_the_check_does_not_depend_on_the_order_quarters_are_fetched(tmp_path):
    ing, _ = ingestion(tmp_path, routes())
    first = ing.ingest_13f_lists("2025q3", "2025q3")      # nothing to compare with yet: stored from the TXT
    assert first["stored"] == ["2025q3"] and stored(ing, "2025q3")[0] == "txt"
    later = ing.ingest_13f_lists("2025q1", "2025q1")      # q1's TXT equals q3's: both repaired
    assert set(later["stored"]) == {"2025q1", "2025q3"} and later["redone"] == ["2025q3"]
    assert stored(ing, "2025q3") == ("pdf", sorted([A, B, C, D]))
    assert stored(ing, "2025q1") == ("pdf", sorted([A, B]))


def test_a_list_stored_from_the_duplicate_before_the_check_is_repaired_on_a_rerun(tmp_path):
    ing, _ = ingestion(tmp_path, routes())
    # what the old code left: every quarter stored from its TXT, manifest without fingerprints
    for q in ("2025q1", "2025q2", "2025q3"):
        df = ing.list_provider.fetch_list(q)
        ing._list_path(q).parent.mkdir(parents=True, exist_ok=True)
        df.to_parquet(ing._list_path(q), index=False)
    assert stored(ing, "2025q3") == ("txt", sorted([A, B]))               # the wrong list
    summary = ing.ingest_13f_lists("2025q1", "2025q3")                     # reopen -> rerun, no force
    assert set(summary["stored"]) == {"2025q1", "2025q3"} and summary["skipped"] == ["2025q2"]
    assert stored(ing, "2025q3") == ("pdf", sorted([A, B, C, D]))
    again = ing.ingest_13f_lists("2025q1", "2025q3")                       # repaired: nothing more to do
    assert again["stored"] == [] and set(again["skipped"]) == {"2025q1", "2025q2", "2025q3"}


@pytest.mark.parametrize("pdf", ["other_quarter", "no_header", "missing"])
def test_without_a_usable_pdf_the_quarter_is_parked_and_its_wrong_list_removed(tmp_path, pdf):
    r = routes(q3_pdf=pdf)
    if pdf == "missing":
        del r[SEC + "/files/investment/13flist2025q3.pdf"]
    ing, _ = ingestion(tmp_path, r)
    ing.ingest_13f_lists("2025q3", "2025q3")                               # stored from the TXT first
    summary = ing.ingest_13f_lists("2025q1", "2025q3")
    assert summary["parked"]["2025q3"]["reason"] == "txt_duplicates_other_quarter"
    assert "pdf_error" in summary["parked"]["2025q3"]["evidence"]
    assert not ing._list_path("2025q3").exists()                           # never readable as 2025q3
    assert set(ing.load_13f_lists()["quarter"]) == {"2025q1", "2025q2"}
    assert json.loads((tmp_path / "lists/manifest.json").read_text())["2025q3"]["status"] == "parked"


def test_the_stage_parks_the_unit_with_the_reason_and_notes_the_other_quarter(tmp_path):
    ing, _ = ingestion(tmp_path, routes(q3_pdf="other_quarter"))
    engine = create_engine(f"sqlite:///{tmp_path}/r.db")
    create_research_schema(engine, production="", out=lambda _l: None)
    s = ResearchSessionFactory(engine)()
    plan = PlanStore(s, "p")
    plan.add_units([__import__("data.backfill.plan", fromlist=["UnitSpec"]).UnitSpec(
        "sec_13f_lists", f"13f:{q}", "sec_13f_list", {"quarter": q}) for q in ("2025q1", "2025q3")])
    s.commit()
    stage = SecListsStage(BackfillContext(cfg=BackfillConfig(), lists=ing))
    units = {u.unit_key: u for u in s.query(BackfillUnit).all()}
    (u, res), = list(stage.execute(s, [units["13f:2025q3"]]))
    assert (res.state, res.outcome) == ("done", "stored")                  # alone: nothing to compare with
    plan.finish(u, res, __import__("datetime").datetime(2026, 12, 12))
    (u, res), = list(stage.execute(s, [units["13f:2025q1"]]))
    plan.finish(u, res, __import__("datetime").datetime(2026, 12, 12))
    s.commit()
    assert (res.state, res.outcome) == (DONE, "stored")                    # q1 from its own PDF
    q3 = s.query(BackfillUnit).filter_by(unit_key="13f:2025q3").one()
    assert (q3.state, q3.last_outcome) == (PARKED, "txt_duplicates_other_quarter")
    s.close()
    engine.dispose()


def test_a_registry_row_restated_by_a_corrected_list_is_appended_as_known_today(tmp_path):
    """A CUSIP the wrong list showed DELETED later than it was (its interval closed late) is
    corrected by a new version known on the day of the correction; earlier reads keep their view."""
    engine = create_engine(f"sqlite:///{tmp_path}/r.db")
    create_research_schema(engine, production="", out=lambda _l: None)
    s = ResearchSessionFactory(engine)()
    V = ValidationStatus.VALIDATED

    def rows(valid_to, closed_known):
        return [IdentifierMapping(f"cusip:{B}", IdentifierType.CUSIP, B, date(2024, 1, 10), "sec_13f_list", V,
                                  date(2023, 12, 15)),
                IdentifierMapping(f"cusip:{B}", IdentifierType.CUSIP, B, closed_known, "sec_13f_list", V,
                                  date(2023, 12, 15), valid_to)]
    reg = SecurityRegistry(s)
    reg.ingest(rows(date(2025, 9, 15), date(2025, 10, 9)))                 # from the wrong 2025q3 list
    fixed, corrected = correct_restated_history(s, rows(date(2025, 3, 15), date(2025, 4, 9)), date(2026, 12, 12))
    assert corrected == [fixed[1].mapping_key] and fixed[1].known_at == date(2026, 12, 12)
    reg.ingest(fixed)                                                      # no "known before" refusal
    sid = s.query(SecurityIdentifierMapping.security_id).first()[0]
    versions = [(m.version, m.valid_to, m.known_at) for m in s.query(SecurityIdentifierMapping)
                .filter_by(security_id=sid).order_by(SecurityIdentifierMapping.version)]
    assert versions[-1] == (3, date(2025, 3, 15), date(2026, 12, 12))
    on = date(2025, 6, 1)
    assert reg.resolve(IdentifierType.CUSIP, B, on, knowledge_date=date(2026, 1, 1)).resolved      # old view
    assert reg.resolve(IdentifierType.CUSIP, B, on).reason_code == "not_valid_on_date"              # corrected
    s.close()
    engine.dispose()


# ---------------------------------------------------------------------------
# Resolution: the quarter without a PDF keeps the shared TXT when the other is settled by its own PDF
# ---------------------------------------------------------------------------

def manifest_of(tmp_path):
    return json.loads((tmp_path / "lists/manifest.json").read_text())


@pytest.mark.parametrize("order", [("2025q1", "2025q2", "2025q3"), ("2025q3",), ("2025q3", "2025q1")])
def test_the_shared_txt_goes_to_the_quarter_whose_url_names_it_when_the_other_has_its_own_pdf(tmp_path, order):
    """The real case: 2025q1 has no PDF; 2025q3's TXT link serves 2025q1's file and 2025q3's own PDF
    lists something else. 2025q3 is read from its PDF, 2025q1 keeps the TXT, whatever the order."""
    ing, _ = ingestion(tmp_path, routes(q1_pdf=False))
    for q in order:
        ing.ingest_13f_lists(q, q)
    final = ing.ingest_13f_lists("2025q1", "2025q3")
    assert final["parked"] == {}
    assert stored(ing, "2025q3") == ("pdf", sorted([A, B, C, D]))
    assert stored(ing, "2025q1") == ("txt", sorted([A, B]))
    res = manifest_of(tmp_path)["2025q1"]["txt_resolution"]
    assert res["reason"] == "txt_shared_resolved_by_other_quarter_pdf"
    assert res["txt_url"].endswith("/13flist2025q1.txt") and res["shared_with"] == {"2025q3": "txt_bytes"}
    by = res["resolved_by"]["2025q3"]
    assert by["pdf_url"].endswith("13flist2025q3.pdf") and len(by["pdf_sha256"]) == 64
    assert by["pdf_content_sha256"] == manifest_of(tmp_path)["2025q3"]["content_sha256"]
    # settled: a re-run (reopen) reads nothing again and stores nothing
    again = ing.ingest_13f_lists("2025q1", "2025q3")
    assert again["stored"] == [] and set(again["skipped"]) == {"2025q1", "2025q2", "2025q3"}


def test_a_parked_quarter_is_repaired_once_the_other_quarter_has_a_usable_pdf(tmp_path):
    ing, sec = ingestion(tmp_path, routes(q1_pdf=False, q3_pdf="other_quarter"))
    first = ing.ingest_13f_lists("2025q1", "2025q3")
    assert set(first["parked"]) == {"2025q1", "2025q3"}                 # neither has a usable PDF: both parked
    assert "not settled from its own PDF" in first["parked"]["2025q1"]["evidence"]["unresolved"]
    # the right 2025q3 PDF becomes available (cache cleared as a reopen on a fresh worker would)
    sec.routes[SEC + "/files/investment/13flist2025q3.pdf"] = fk.pdf_list(Q3, 2025, 3, RUN[3])
    (tmp_path / "raw/13flist2025q3.pdf").unlink()
    fixed = ing.ingest_13f_lists("2025q1", "2025q3")
    assert fixed["parked"] == {} and set(fixed["stored"]) == {"2025q1", "2025q3"}
    assert "2025q1" in fixed["resolved"]
    assert stored(ing, "2025q1") == ("txt", sorted([A, B]))


def test_when_the_other_quarters_pdf_lists_the_same_cusips_the_txt_is_its_and_stays_parked_here(tmp_path):
    """2025q3's own PDF lists exactly the shared TXT's CUSIPs: the TXT is 2025q3's list, so 2025q1
    (no PDF) cannot claim it."""
    r = routes(q1_pdf=False)
    r[SEC + "/files/investment/13flist2025q3.pdf"] = fk.pdf_list(Q1, 2025, 3, RUN[3])
    ing, _ = ingestion(tmp_path, r)
    summary = ing.ingest_13f_lists("2025q1", "2025q3")
    assert stored(ing, "2025q3")[0] == "pdf"
    assert "same CUSIPs as 2025q3" in summary["parked"]["2025q1"]["evidence"]["unresolved"]
    assert not ing._list_path("2025q1").exists()


def test_the_txt_is_not_claimed_when_it_is_a_copy_of_a_neighbouring_quarter(tmp_path):
    q2_same = [(A, "ALPHA FIXTURE INCORPORATED", "COM"), (B, "BRAVO FIXTURE CORPORATION", "COM")]
    ing, _ = ingestion(tmp_path, routes(q1_pdf=False, q2_rows=q2_same))
    summary = ing.ingest_13f_lists("2025q1", "2025q3")
    assert "same CUSIPs as the stored 2025q2 list" in summary["parked"]["2025q1"]["evidence"]["unresolved"]


def test_a_quarter_missing_from_the_store_opens_no_gap_and_flags_no_reuse():
    """While 2025q1 was parked the history skipped it. Gaps are counted between INGESTED lists, so a
    missing quarter is not a gap: no ``reappeared_after_gap``, and a rename across it stays a rename."""
    from data.providers.identifiers.validation import cusip_history
    from pit_chain_fixture import list_frame

    q4 = list_frame([(A, "FACEBOOK FIXTURE INC", "CL A")], 2024, 4, "2025-01-03")
    q2 = list_frame([(A, "METAVERSE PLATFORMS INC", "CL A")], 2025, 2, "2025-07-02")
    h = cusip_history(pd.concat([q4, q2], ignore_index=True)).set_index("cusip")
    assert h.loc[A, "history_flags"] == "issuer_name_changed;issuer_renamed_unrelated_words"


def test_the_registry_closes_the_one_quarter_hole_when_the_parked_list_comes_back(tmp_path):
    """C is ADDED in 2025q1, D is DELETED in 2025q1. Ingested while 2025q1 was parked, C starts at
    2025q2 and D looks still listed; after 2025q1 is restored the re-ingest adds C's earlier start
    (a new interval, at the list's publication date, as a first correct pass would) and D's closing
    version. Nothing already stored is contradicted, so nothing is re-dated; no error is raised."""
    from data.providers.identifiers import records as rec
    from data.providers.identifiers.validation import cusip_history
    from data.security_master.adapters import mappings_from_discovery_records
    from pit_chain_fixture import list_frame

    q4 = list_frame([(A, "ALPHA FIXTURE INC", "COM"), (D, "DELTA FIXTURE INC", "COM")], 2024, 4, "2025-01-03")
    q1 = list_frame([(A, "ALPHA FIXTURE INC", "COM"), (C, "CHARLIE FIXTURE CO", "COM", "ADDED"),
                     (D, "DELTA FIXTURE INC", "COM", "DELETED")], 2025, 1, "2025-04-02")
    q2 = list_frame([(A, "ALPHA FIXTURE INC", "COM"), (C, "CHARLIE FIXTURE CO", "COM")], 2025, 2, "2025-07-02")

    def rows(frames):
        h = cusip_history(pd.concat(frames, ignore_index=True))
        assert not h["history_flags"].str.contains("possible_cusip_reuse").any()
        return mappings_from_discovery_records(rec.mapping_records_from_13f_list(h))[0]

    engine = create_engine(f"sqlite:///{tmp_path}/r.db")
    create_research_schema(engine, production="", out=lambda _l: None)
    s = ResearchSessionFactory(engine)()
    reg = SecurityRegistry(s)
    reg.ingest(rows([q4, q2]))                                             # 2025q1 parked
    assert not reg.resolve(IdentifierType.CUSIP, C, date(2025, 4, 1)).resolved
    fixed, corrected = correct_restated_history(s, rows([q4, q1, q2]), date(2026, 12, 13))
    assert corrected == []
    reg.ingest(fixed)
    assert reg.resolve(IdentifierType.CUSIP, C, date(2025, 4, 1)).resolved
    assert reg.resolve(IdentifierType.CUSIP, C, date(2025, 4, 1), knowledge_date=date(2025, 4, 1)).reason_code \
        in ("no_usable_mapping", "not_valid_on_date")                     # not knowable before the list was public
    assert reg.resolve(IdentifierType.CUSIP, D, date(2025, 6, 1)).reason_code == "not_valid_on_date"
    c_ids = {sid for (sid,) in s.query(SecurityIdentifierMapping.security_id).filter_by(value=C)}
    assert len(c_ids) == 1                                                 # the earlier start joined the same ID
    s.close()
    engine.dispose()


def test_reopening_the_stage_repairs_a_quarter_parked_before_the_resolution_rule(tmp_path):
    """The worker's state after 1281a795: 2025q3 stored from its PDF, 2025q1 PARKED (no PDF). Reopening
    the stage re-runs only finished units (2025q3); the parked partner is decided again with it."""
    from datetime import datetime

    from data.backfill.plan import Result, UnitSpec

    ing, _ = ingestion(tmp_path, routes(q1_pdf=False))
    ing.ingest_13f_lists("2025q1", "2025q3")
    manifest = manifest_of(tmp_path)
    ing._list_path("2025q1").unlink()
    manifest["2025q1"] = {"status": "parked", "reason": "txt_duplicates_other_quarter",
                          "duplicate_of": {"2025q3": "txt_bytes"}, "txt_sha256": manifest["2025q1"]["txt_sha256"]}
    (tmp_path / "lists/manifest.json").write_text(json.dumps(manifest))

    engine = create_engine(f"sqlite:///{tmp_path}/r.db")
    create_research_schema(engine, production="", out=lambda _l: None)
    s = ResearchSessionFactory(engine)()
    plan = PlanStore(s, "p")
    plan.add_units([UnitSpec("sec_13f_lists", f"13f:{q}", "sec_13f_list", {"quarter": q})
                    for q in ("2025q1", "2025q3")])
    s.commit()
    units = {u.unit_key: u for u in s.query(BackfillUnit).all()}
    plan.finish(units["13f:2025q1"], Result(PARKED, "txt_duplicates_other_quarter", "parked"), datetime(2026, 12, 12))
    plan.finish(units["13f:2025q3"], Result(DONE, "stored", "stored"), datetime(2026, 12, 12))
    s.commit()
    assert plan.reopen("sec_13f_lists") == 1                               # only the finished 2025q3
    stage = SecListsStage(BackfillContext(cfg=BackfillConfig(), lists=ing))
    (u, res), = list(stage.execute(s, [units["13f:2025q3"]]))
    plan.finish(u, res, datetime(2026, 12, 13))
    s.commit()
    assert stored(ing, "2025q1") == ("txt", sorted([A, B]))
    q1 = s.query(BackfillUnit).filter_by(unit_key="13f:2025q1").one()
    assert (q1.state, q1.last_outcome) == (DONE, "txt_shared_resolved_by_other_quarter_pdf")
    s.close()
    engine.dispose()
