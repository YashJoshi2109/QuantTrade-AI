"""Mapping validation: surface what is ambiguous or conflicting, never pick.

``cusip_history``     per-CUSIP history across 13(f) lists, with flags for check-digit
                      failures, issuer-name changes, reappearance after a gap or a
                      deletion, and possible CUSIP reuse by an unrelated issuer.
``validate_mappings`` cross-row checks on OpenFIGI mappings: one FIGI reached from
                      several CUSIPs, one ticker answered by several securities, a
                      name that shares nothing with the SEC issuer name.
``ticker_reuse``      tickers that different issuers used over time, from dated
                      CUSIP-symbol observations (fails-to-deliver files).

Flags are information for the consumer.  No function here drops a row.
"""
from __future__ import annotations

import re
from typing import List, Optional

import pandas as pd

_SUFFIX = {"INC", "INCORPORATED", "CORP", "CORPORATION", "CO", "COMPANY", "LTD", "LIMITED", "PLC", "NV", "SA",
           "AG", "LP", "LLC", "THE", "NEW", "DEL", "DE", "HLDGS", "HOLDINGS", "HLDG", "GROUP", "GRP", "TR",
           "TRUST", "CL", "COM", "N", "V", "S", "A"}

HISTORY_COLUMNS = [
    "cusip", "first_quarter", "last_quarter", "n_quarters", "first_available_at", "last_available_at",
    "first_content_as_of", "last_content_as_of", "last_status", "deleted_quarter", "issuer_name_first",
    "issuer_name_last", "n_issuer_names", "min_name_similarity", "description_last", "security_class",
    "cusip_check", "is_mappable", "history_flags",
]


def name_tokens(name: object) -> frozenset:
    words = re.sub(r"[^A-Z0-9 ]", " ", str(name or "").upper().replace("&", " AND ")).split()
    core = [w for w in words if w not in _SUFFIX]
    return frozenset(core or words)


def name_similarity(a: object, b: object) -> float:
    """Jaccard overlap of the name words (corporate suffixes ignored): 1 same, 0 nothing
    shared.  Names with no common word but the same first four letters ("AARON RENTS" /
    "AARONS", abbreviations of one name) score 0.5, so they read as a rename."""
    ta, tb = name_tokens(a), name_tokens(b)
    if not ta or not tb:
        return 0.0
    score = len(ta & tb) / len(ta | tb)
    if score == 0.0:
        la, lb = (re.sub(r"[^A-Z0-9]", "", str(x).upper()) for x in (a, b))
        if len(la) >= 4 and la[:4] == lb[:4]:
            return 0.5
    return score


def _qord(q: pd.Series) -> pd.Series:
    return q.str[:4].astype(int) * 4 + q.str[5].astype(int)


def cusip_history(observations: pd.DataFrame) -> pd.DataFrame:
    """One row per CUSIP over the list rows given (``HISTORY_COLUMNS``).

    Pass only rows knowable at the as-of date; this function does not filter by date.
    ``history_flags`` (";"-joined):

    * ``bad_check_digit``          the CUSIP fails its check digit and is not an option row
    * ``option_pseudo_cusip``      a CALL/PUT row of the list, not a security identifier
    * ``issuer_name_changed``      the issuer name differs between two consecutive lists
    * ``issuer_renamed_unrelated_words``  a name change where the two names share no word
                                   ("FACEBOOK INC" -> "META PLATFORMS INC") while the CUSIP stayed
                                   on every list in between: a rename of the same security.
                                   Information only, not a reason to hold the CUSIP back
    * ``possible_cusip_reuse``     a name change where the two names share no word AND the CUSIP
                                   was not continuously listed across it: the row with the new name
                                   comes after a gap in the ingested lists, after a list that marked
                                   the CUSIP DELETED, or is itself marked ADDED. A CUSIP can only be
                                   given to another security after it was retired, and a retired
                                   security leaves the list, so a continuous run of lists is the
                                   same security under a new name
    * ``reappeared_after_gap``     absent from at least one ingested list in between
    * ``relisted_after_deletion``  present again after a list marked it DELETED

    Before 2026-12-12 every name change with no common word was ``possible_cusip_reuse``. That
    held back real renames (FB -> META, CUSIP 30303M102): the registry dropped the CUSIP's
    13(f) record, so the security was on "no 13(f) list" for the symbol rule.
    """
    if observations.empty:
        return pd.DataFrame(columns=HISTORY_COLUMNS)
    o = observations.copy()
    o["_q"] = _qord(o["quarter"])
    rank = {q: i for i, q in enumerate(sorted(o["_q"].unique()))}
    o["_rank"] = o["_q"].map(rank)
    o = o.sort_values(["cusip", "_q"], kind="stable").drop_duplicates(["cusip", "_q"], keep="last")
    g = o.groupby("cusip", sort=False)
    prev_name, prev_rank, prev_status = g["issuer_name"].shift(), g["_rank"].shift(), g["status"].shift()
    changed = prev_name.notna() & (prev_name != o["issuer_name"])
    o["_sim"] = 1.0
    if changed.any():
        o.loc[changed, "_sim"] = [name_similarity(a, b) for a, b in zip(prev_name[changed], o.loc[changed, "issuer_name"])]
    o["_changed"] = changed & (o["_sim"] < 1.0)
    o["_gap"] = prev_rank.notna() & (o["_rank"] - prev_rank > 1)
    o["_relisted"] = prev_status.eq("DELETED")
    unrelated = changed & (o["_sim"] == 0.0)
    o["_reuse"] = unrelated & (o["_gap"] | o["_relisted"] | o["status"].eq("ADDED"))
    o["_renamed"] = unrelated & ~o["_reuse"]
    o["_deleted_q"] = o["quarter"].where(o["status"] == "DELETED")
    g = o.groupby("cusip", sort=True)
    h = g.agg(
        first_quarter=("quarter", "first"), last_quarter=("quarter", "last"), n_quarters=("quarter", "size"),
        first_available_at=("available_at", "min"), last_available_at=("available_at", "max"),
        first_content_as_of=("content_as_of", "min"), last_content_as_of=("content_as_of", "max"),
        last_status=("status", "last"), deleted_quarter=("_deleted_q", "last"),
        issuer_name_first=("issuer_name", "first"), issuer_name_last=("issuer_name", "last"),
        n_issuer_names=("issuer_name", "nunique"), min_name_similarity=("_sim", "min"),
        description_last=("description", "last"), security_class=("security_class", "last"),
        cusip_check=("cusip_check", "last"), is_mappable=("is_mappable", "last"),
        _changed=("_changed", "any"), _gap=("_gap", "any"), _relisted=("_relisted", "any"),
        _reuse=("_reuse", "any"), _renamed=("_renamed", "any"),
    ).reset_index()
    h["deleted_quarter"] = h["deleted_quarter"].fillna("")
    option = h["security_class"].isin(["option_call", "option_put"])

    def flags(r) -> str:
        f: List[str] = []
        if r["_option"]:
            f.append("option_pseudo_cusip")
        elif r["cusip_check"] != "ok":
            f.append(str(r["cusip_check"]))
        if r["_changed"]:
            f.append("issuer_name_changed")
            if r["_renamed"]:
                f.append("issuer_renamed_unrelated_words")
            if r["_reuse"]:
                f.append("possible_cusip_reuse")
        if r["_gap"]:
            f.append("reappeared_after_gap")
        if r["_relisted"]:
            f.append("relisted_after_deletion")
        return ";".join(f)

    h["_option"] = option
    h["history_flags"] = h.apply(flags, axis=1) if len(h) else ""
    return h[HISTORY_COLUMNS]


def validate_mappings(mappings: pd.DataFrame, securities: Optional[pd.DataFrame] = None) -> pd.DataFrame:
    """``mappings`` plus ``mapping_flags`` (";"-joined), statuses untouched:

    * ``figi_shared_by_cusips``     the same composite FIGI is reached from another CUSIP
      (a CUSIP change of one security, or a conflict: the consumer decides)
    * ``ticker_shared_by_figis``    another mapped security has the same latest ticker
      and exchange code (ticker reuse)
    * ``name_differs_from_sec``     OpenFIGI's name shares no word with the SEC issuer
      name (``securities``: cusip, issuer_name); a rename or a reused CUSIP
    """
    m = mappings.copy()
    flags = pd.Series([[] for _ in range(len(m))], index=m.index)
    mapped = m["mapping_status"] == "mapped"

    by_figi = m[mapped].groupby("composite_figi")["id_value"].nunique()
    shared = mapped & m["composite_figi"].map(by_figi).fillna(0).gt(1)
    by_ticker = m[mapped].groupby(["openfigi_ticker", "openfigi_exch_code"])["composite_figi"].nunique()
    key = pd.MultiIndex.from_frame(m[["openfigi_ticker", "openfigi_exch_code"]])
    reused = mapped & pd.Series(by_ticker.reindex(key).to_numpy(), index=m.index).fillna(0).gt(1)
    differs = pd.Series(False, index=m.index)
    if securities is not None and not securities.empty:
        sec_name = securities.drop_duplicates("cusip", keep="last").set_index("cusip")["issuer_name"]
        names = m["cusip"].map(sec_name)
        differs = mapped & names.notna() & pd.Series(
            [name_similarity(a, b) == 0.0 for a, b in zip(m["openfigi_name"], names)], index=m.index)
    for mask, label in ((shared, "figi_shared_by_cusips"), (reused, "ticker_shared_by_figis"),
                        (differs, "name_differs_from_sec")):
        for i in m.index[mask]:
            flags[i].append(label)
    m["mapping_flags"] = flags.map(";".join)
    return m


def ticker_reuse(symbols: pd.DataFrame) -> pd.DataFrame:
    """Tickers used by more than one issuer in dated (cusip, symbol) observations.

    The issuer is the first six CUSIP characters, so a new share class or a CUSIP
    change of the same issuer is not reuse.  Returns the observation rows of every
    reused ticker (symbol, cusip, issuer_code, first_settlement_date,
    last_settlement_date, description), oldest first."""
    cols = ["symbol", "cusip", "issuer_code", "first_settlement_date", "last_settlement_date", "description"]
    if symbols.empty:
        return pd.DataFrame(columns=cols)
    s = symbols[symbols["symbol"].astype(str).str.len() > 0].copy()
    s["issuer_code"] = s["cusip"].str[:6]
    s = (s.groupby(["symbol", "cusip", "issuer_code"], as_index=False)
          .agg(first_settlement_date=("first_settlement_date", "min"),
               last_settlement_date=("last_settlement_date", "max"), description=("description", "last")))
    n = s.groupby("symbol")["issuer_code"].transform("nunique")
    return s[n > 1].sort_values(["symbol", "first_settlement_date"])[cols].reset_index(drop=True)
