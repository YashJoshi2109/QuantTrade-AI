"""Plain output records of the identifier layer, for consumers outside this package.

This package assigns no internal security id and no lifecycle status.  It emits
two kinds of dated facts:

* ``IdentifierMappingRecord``: "identifier X denotes / is linked to a security with
  these attributes", with the date the fact became publicly knowable.
* ``DelistingEvidenceRecord``: "this happened to an issuer or security" (a list
  deletion, a Form 25 filing), with the event date and the knowable date.

``knowable_at`` is the first date the fact may be used in a point-in-time read.
``pit_safe`` is False for facts fetched today about the past (OpenFIGI): they
resolve identity and must not be used as evidence about any date before
``knowable_at``.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional

import pandas as pd


@dataclass(frozen=True)
class IdentifierMappingRecord:
    id_type: str                         # CUSIP | CINS | TICKER
    id_value: str
    source: str                          # sec_13f_list | openfigi | sec_ftd
    knowable_at: Optional[pd.Timestamp]  # first date this fact was public (None: never fetched)
    pit_safe: bool                       # False: fetched now, identity resolution only
    validation_status: str               # ok | mapped | ambiguous | unmapped | invalid_identifier | error | bad_check_digit ...
    validation_reason: str = ""
    valid_from: Optional[pd.Timestamp] = None   # first date the source shows the fact holding
    valid_to: Optional[pd.Timestamp] = None     # last date the source shows it holding (not "ended")
    attributes: Dict[str, Any] = field(default_factory=dict)   # what the source says about the security
    flags: str = ""                      # ";"-joined validation flags

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class DelistingEvidenceRecord:
    event: str                           # sec_13f_list_deleted | form_25 | form_25_nse | form_15 ...
    source: str                          # sec_13f_list | edgar_form_index
    knowable_at: pd.Timestamp
    event_date: Optional[pd.Timestamp]   # date the source gives for the event (filing date, quarter end)
    id_type: str                         # CUSIP | CIK
    id_value: str
    name: str = ""
    reference: str = ""                  # accession number or list quarter
    attributes: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _ts(v: Any) -> Optional[pd.Timestamp]:
    return None if v is None or pd.isna(v) else pd.Timestamp(v)


def _v(v: Any) -> Any:
    """A cell value with pandas' missing markers (NaN, NaT, NA) turned into None."""
    return None if not isinstance(v, (str, list, dict)) and pd.isna(v) else v


def _s(v: Any) -> str:
    return "" if v is None or (not isinstance(v, str) and pd.isna(v)) else str(v)


def mapping_records_from_13f_list(history: pd.DataFrame) -> List[IdentifierMappingRecord]:
    """One record per CUSIP from ``validation.cusip_history`` output."""
    out = []
    for r in history.to_dict("records"):
        out.append(IdentifierMappingRecord(
            id_type="CINS" if r["cusip"][:1].isalpha() else "CUSIP", id_value=r["cusip"], source="sec_13f_list",
            knowable_at=_ts(r["first_available_at"]), pit_safe=True,
            validation_status=_s(r["cusip_check"]), validation_reason="" if r["is_mappable"] else "not a mappable CUSIP",
            valid_from=_ts(r["first_content_as_of"]), valid_to=_ts(r["last_content_as_of"]),
            attributes={"issuer_name": _s(r["issuer_name_last"]), "description": _s(r["description_last"]),
                        "security_class": _s(r["security_class"]), "first_quarter": r["first_quarter"],
                        "last_quarter": r["last_quarter"], "n_quarters": int(r["n_quarters"]),
                        "deleted_quarter": _s(r["deleted_quarter"]),
                        "last_available_at": _ts(r["last_available_at"])},
            flags=_s(r["history_flags"])))
    return out


def mapping_records_from_openfigi(mappings: pd.DataFrame) -> List[IdentifierMappingRecord]:
    """One record per OpenFIGI mapping row (``openfigi.MAPPING_COLUMNS`` plus optional flags)."""
    out = []
    for r in mappings.to_dict("records"):
        id_type = {"ID_CUSIP": "CUSIP", "ID_CINS": "CINS"}.get(r["id_type"], r["id_type"])
        out.append(IdentifierMappingRecord(
            id_type=id_type, id_value=r["id_value"], source="openfigi", knowable_at=_ts(r["fetched_at"]),
            pit_safe=False, validation_status=r["mapping_status"], validation_reason=_s(r["mapping_reason"]),
            attributes={"figi": _v(r["figi"]), "composite_figi": _v(r["composite_figi"]),
                        "share_class_figi": _v(r["share_class_figi"]), "latest_ticker": _v(r["openfigi_ticker"]),
                        "name": _v(r["openfigi_name"]), "exch_code": _v(r["openfigi_exch_code"]),
                        "security_type": _v(r["openfigi_security_type"]),
                        "security_type2": _v(r["openfigi_security_type2"]),
                        "market_sector": _v(r["openfigi_market_sector"]), "n_candidates": int(r["n_candidates"]),
                        "candidates": r["candidates"]},
            flags=_s(r.get("mapping_flags"))))
    return out


def mapping_records_from_ftd(symbols: pd.DataFrame) -> List[IdentifierMappingRecord]:
    """One record per (CUSIP, symbol) pair seen in one fails-to-deliver file."""
    out = []
    for r in symbols.to_dict("records"):
        out.append(IdentifierMappingRecord(
            id_type="CINS" if r["cusip"][:1].isalpha() else "CUSIP", id_value=r["cusip"], source="sec_ftd",
            knowable_at=_ts(r["available_at"]), pit_safe=True, validation_status=r["cusip_check"],
            valid_from=_ts(r["first_settlement_date"]), valid_to=_ts(r["last_settlement_date"]),
            attributes={"ticker": r["symbol"], "description": _s(r["description"]), "n_days": int(r["n_days"]),
                        "file": r["file_key"], "available_at_basis": r["available_at_basis"]},
            flags=_s(r.get("flags"))))
    return out


def delisting_evidence_from_13f_list(observations: pd.DataFrame) -> List[DelistingEvidenceRecord]:
    """A ``DELETED`` row: the security ceased to be a 13(f) security since the previous
    list.  The list gives no reason and no exact date."""
    rows = observations[observations["status"] == "DELETED"]
    return [DelistingEvidenceRecord(
        event="sec_13f_list_deleted", source="sec_13f_list", knowable_at=pd.Timestamp(r["available_at"]),
        event_date=_ts(r["content_as_of"]), id_type="CUSIP", id_value=r["cusip"], name=_s(r["issuer_name"]),
        reference=r["quarter"],
        attributes={"description": _s(r["description"]), "security_class": r["security_class"],
                    "event_date_meaning": "list content date; deletion happened since the previous list"})
        for r in rows.to_dict("records")]


def delisting_evidence_from_form_index(filings: pd.DataFrame) -> List[DelistingEvidenceRecord]:
    """One record per (filing, issuer) from ``sec_delisting.parse_form_index`` output."""
    rows = filings[filings["role"] == "issuer"]
    return [DelistingEvidenceRecord(
        event="form_" + r["form"].lower().replace("-", "_").replace("/", "_"), source="edgar_form_index",
        knowable_at=pd.Timestamp(r["available_at"]), event_date=_ts(r["date_filed"]), id_type="CIK",
        id_value=r["cik"], name=_s(r["company_name"]), reference=r["accession"],
        attributes={"form": r["form"], "filed_by_cik": _s(r["filer_cik"]), "file_name": r["file_name"],
                    "event_date_meaning": "EDGAR filing date"})
        for r in rows.to_dict("records")]
