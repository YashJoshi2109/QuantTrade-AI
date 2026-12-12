"""One invented world for the point-in-time chain tests. No network, no vendor data.

Four securities, first half of 2024. Every identifier is made up: the CUSIPs
use issuer numbers 990xxx (reserved by the CUSIP system for private use, so
they cannot be a real security), the CIKs are above any assigned one.

    NORTH   one security, renamed: ticker OLDN until 2024-02-29, NEWN from 2024-03-01.
            2-for-1 split ex 2024-04-15, cash dividend 0.50 ex 2024-05-15. Still trading.
    FAILCO  ticker RUSE until its last bar on 2024-03-28. Form 25 filed 2024-03-29.
    REUSER  a different company that takes the ticker RUSE from 2024-05-01.
    GONECO  ticker GONE until its last bar on 2024-04-30. Form 25 filed 2024-05-01.
            Nothing says what holders received.

Everything is produced in the real file formats and passed through the real
parsers and converters of the discovery layer; bars come from the fake Alpaca
transport through the real provider.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Any, Dict, List

import pandas as pd

import identifier_fakes as fk
from alpaca_fake import Company, FakeAlpaca, make_http, now_fn
from data.ingestion import security_lists as sl
from data.providers.identifiers import openfigi as of
from data.providers.identifiers import records as rec
from data.providers.identifiers import sec_13f_list as L
from data.providers.identifiers import sec_delisting as sd
from data.providers.identifiers import sec_ftd as ftd
from data.providers.identifiers import validation as v
from data.providers.ohlcv.alpaca import AlpacaRawProvider
from test_openfigi_provider import FakeSession, row

NORTH, FAILCO, REUSER, GONECO = (fk.cusip(b) for b in ("99000110", "99000210", "99000310", "99000410"))
FIGI_NORTH, FIGI_REUSER, FIGI_GONECO = "BBG00PIT0001", "BBG00PIT0003", "BBG00PIT0004"
CIK_FAILCO, CIK_GONECO = "9990000002", "9990000004"

FIRST_DAY = date(2024, 1, 2)
RENAME_DAY = date(2024, 3, 1)             # first day under NEWN
FAILCO_LAST_BAR = date(2024, 3, 28)
GONECO_LAST_BAR = date(2024, 4, 30)
REUSE_DAY = date(2024, 5, 1)              # first day the other company carries RUSE
SPLIT_EX = date(2024, 4, 15)
DIVIDEND_EX = date(2024, 5, 15)
DIVIDEND_CASH = 0.50
LAST_DAY = date(2024, 6, 28)
OPENFIGI_FETCHED = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)

SOURCE = "alpaca:sip:raw"

_NAMES = {NORTH: "NORTH FIXTURE CORP", FAILCO: "FAILCO FIXTURE INC", REUSER: "REUSER FIXTURE INC",
          GONECO: "GONECO FIXTURE INC"}


def list_frame(rows, year: int, qtr: int, run_date: str) -> pd.DataFrame:
    """Invented rows -> the 80-column TXT layout -> the real parser and frame builder."""
    parsed, _ = L.parse_txt(fk.txt_list(rows))
    return L.build_frame(parsed, year=year, qtr=qtr, run_date=pd.Timestamp(run_date), source_format="txt",
                         source_url="fixture", publication_lag_days=7, fallback_lag_days=30)


def list_observations() -> pd.DataFrame:
    """Three official lists: 2023q4 (public 2024-01-10), 2024q1 (2024-04-09), 2024q2 (2024-07-09)."""
    def r(c, status=""):
        return (c, _NAMES[c], "COM", status)

    return pd.concat([
        list_frame([r(NORTH), r(FAILCO), r(GONECO)], 2023, 4, "2024-01-03"),
        list_frame([r(NORTH), r(FAILCO), r(GONECO), r(REUSER, "ADDED")], 2024, 1, "2024-04-02"),
        list_frame([r(NORTH), r(FAILCO, "DELETED"), r(GONECO, "DELETED"), r(REUSER)], 2024, 2, "2024-07-02"),
    ], ignore_index=True)


def ftd_symbols() -> pd.DataFrame:
    """Fails-to-deliver observations: who carried which ticker, and when."""
    def pair(c, sym, first: date, last: date) -> List[str]:
        return [f"{d:%Y%m%d}|{c}|{sym}|100|{_NAMES[c]}|1.00" for d in (first, last)]

    lines = (pair(NORTH, "OLDN", FIRST_DAY, date(2024, 2, 29)) + pair(NORTH, "NEWN", RENAME_DAY, LAST_DAY)
             + pair(FAILCO, "RUSE", FIRST_DAY, FAILCO_LAST_BAR) + pair(REUSER, "RUSE", REUSE_DAY, LAST_DAY)
             + pair(GONECO, "GONE", FIRST_DAY, GONECO_LAST_BAR))
    rows, newest = ftd.parse_ftd_zip(fk.ftd_zip({"cnsfails.txt": ((2024, 7, 10), lines)}))
    return ftd.symbol_observations(rows, ftd.FtdRef("202406b", "fixture", pd.Timestamp("2024-06-30")), newest)


def openfigi_mappings(extra_answers: Dict[str, Any] = None, cusips=None) -> pd.DataFrame:
    """OpenFIGI answers fetched on 2026-12-02 through the real provider and a fake session.
    FAILCO is unknown to it; GONECO is answered with its last ticker."""
    answers = {
        NORTH: {"data": [row(FIGI_NORTH, "NEWN", share_class="BBG00PITS001", name=_NAMES[NORTH])]},
        REUSER: {"data": [row(FIGI_REUSER, "RUSE", share_class="BBG00PITS003", name=_NAMES[REUSER])]},
        GONECO: {"data": [row(FIGI_GONECO, "GONE", share_class="BBG00PITS004", name=_NAMES[GONECO])]},
    }
    answers.update(extra_answers or {})
    provider = of.OpenFIGIProvider(api_key="", session=FakeSession(answers), now=lambda: OPENFIGI_FETCHED,
                                   sleep=lambda s: None)
    return v.validate_mappings(provider.map_cusips(cusips or [NORTH, FAILCO, REUSER, GONECO]))


FORM_INDEX = f"""Description:           Master Index of EDGAR Dissemination Feed by Form Type

Form Type   Company Name                                                  CIK         Date Filed  File Name
---------------------------------------------------------------------------------------------------------------------------------------------
25               FAILCO FIXTURE INC                                            {CIK_FAILCO}  2024-03-29  edgar/data/{CIK_FAILCO}/{CIK_FAILCO}-24-000001.txt
25               GONECO FIXTURE INC                                            {CIK_GONECO}  2024-05-01  edgar/data/{CIK_GONECO}/{CIK_GONECO}-24-000002.txt
"""


@dataclass
class Discovery:
    """What the discovery layer hands to the security master."""
    mapping_records: List[rec.IdentifierMappingRecord]
    delisting_records: List[rec.DelistingEvidenceRecord]


def discovery(as_of: str = "2024-08-01") -> Discovery:
    """All four sources through the real converters, as knowable on ``as_of``
    (OpenFIGI is included whatever the date: it is identity resolution, not history)."""
    obs = list_observations()
    known = sl.knowable(obs, as_of)
    return Discovery(
        mapping_records=(rec.mapping_records_from_13f_list(sl.ever_listed_as_of(obs, as_of))
                         + rec.mapping_records_from_ftd(ftd_symbols())
                         + rec.mapping_records_from_openfigi(openfigi_mappings())),
        delisting_records=(rec.delisting_evidence_from_form_index(sd.parse_form_index(FORM_INDEX))
                           + rec.delisting_evidence_from_13f_list(known)),
    )


def alpaca_world() -> FakeAlpaca:
    """The four companies behind the fake Alpaca transport. Prices are invented:
    a raw close that rises one cent a calendar day and halves on the split."""
    fake = FakeAlpaca([
        Company([("OLDN", None, date(2024, 2, 29)), ("NEWN", RENAME_DAY, None)], FIRST_DAY, date(2026, 12, 2),
                base=100.0, splits=[(SPLIT_EX, 2.0)], dividends=[(DIVIDEND_EX, DIVIDEND_CASH)]),
        Company([("RUSE", None, FAILCO_LAST_BAR)], FIRST_DAY, FAILCO_LAST_BAR, base=20.0),
        Company([("RUSE", REUSE_DAY, None)], REUSE_DAY, date(2026, 12, 2), base=50.0),
        Company([("GONE", None, GONECO_LAST_BAR)], FIRST_DAY, GONECO_LAST_BAR, base=10.0),
    ])
    fake.actions["forward_splits"] = [{"id": "fixture-split-1", "symbol": "NEWN", "ex_date": SPLIT_EX.isoformat(),
                                       "process_date": SPLIT_EX.isoformat(), "old_rate": 1, "new_rate": 2}]
    return fake


def raw_provider(fake: FakeAlpaca) -> AlpacaRawProvider:
    return AlpacaRawProvider(make_http(fake), feed="sip", now=now_fn)
