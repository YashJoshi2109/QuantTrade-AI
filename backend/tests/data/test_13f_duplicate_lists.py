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


def routes(*, q3_txt=None, q3_pdf="own", order=("2025q1", "2025q2", "2025q3")):
    """The 2025q3 TXT link serves the 2025q1 file (byte-identical), as on the real page."""
    rows = {1: Q1, 2: Q2, 3: Q3}
    links = []
    out = {}
    for q in order:
        n = int(q[-1])
        txt = f"/files/investment/13flist{q}{'-txt' if n == 3 else ''}.txt"
        pdf = f"/files/investment/13flist{q}.pdf"
        links += [(pdf, "PDF"), (txt, "TXT")]
        out[SEC + txt] = fk.txt_list(Q1 if n == 3 and q3_txt is None else (q3_txt or rows[n]))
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
