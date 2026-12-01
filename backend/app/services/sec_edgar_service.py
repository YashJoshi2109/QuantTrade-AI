"""SEC EDGAR free API integration — CIK lookup, company facts, financial parsing, AI insights."""
from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Optional

import requests
from sqlalchemy.orm import Session

logger = logging.getLogger(__name__)

USER_AGENT = "QuantTrade/1.0 yashjosh7486@gmail.com"
EDGAR_BASE = "https://data.sec.gov"
SEC_HEADERS = {"User-Agent": USER_AGENT, "Accept-Encoding": "gzip, deflate"}
_CIK_CACHE: dict[str, str] = {}   # in-memory ticker→CIK cache
_CIK_CACHE_TS: float = 0.0


# ── CIK lookup ────────────────────────────────────────────────────────

def get_cik(ticker: str) -> Optional[str]:
    """Return zero-padded 10-digit CIK for ticker, or None if not found.
    Uses SEC's bulk ticker JSON (cached in memory 4 hours).
    """
    global _CIK_CACHE, _CIK_CACHE_TS
    ticker = ticker.upper().replace(".", "-")  # BRK-B handling
    if _CIK_CACHE and (time.time() - _CIK_CACHE_TS) < 14400:
        return _CIK_CACHE.get(ticker)

    try:
        resp = requests.get(
            "https://www.sec.gov/files/company_tickers.json",
            headers=SEC_HEADERS, timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        _CIK_CACHE = {
            v["ticker"].upper(): str(v["cik_str"]).zfill(10)
            for v in data.values()
        }
        _CIK_CACHE_TS = time.time()
        logger.info("Loaded %d CIK mappings from SEC", len(_CIK_CACHE))
    except Exception as e:
        logger.warning("CIK fetch failed: %s", e)
    return _CIK_CACHE.get(ticker)


# ── S3 caching helpers ─────────────────────────────────────────────────

_S3 = None


def _s3_client():
    """One shared client with tight timeouts: boto3's defaults (60s connect +
    60s read, 4 retries) let one S3 hiccup hold a request thread for minutes."""
    global _S3
    if _S3 is None:
        import boto3
        from botocore.config import Config

        _S3 = boto3.client(
            "s3",
            config=Config(connect_timeout=3, read_timeout=15, retries={"max_attempts": 2, "mode": "standard"}),
        )
    return _S3

def _s3_get(key: str) -> Optional[dict]:
    """Return parsed JSON from S3 key, or None if missing/expired."""
    try:
        s3 = _s3_client()
        obj = s3.get_object(Bucket="quanttrade-ml-artifacts-208638972407", Key=key)
        return json.loads(obj["Body"].read())
    except Exception:
        return None


def _s3_put(key: str, data: dict) -> None:
    """Write JSON to S3 key."""
    try:
        s3 = _s3_client()
        s3.put_object(
            Bucket="quanttrade-ml-artifacts-208638972407",
            Key=key,
            Body=json.dumps(data).encode(),
            ContentType="application/json",
        )
    except Exception as e:
        logger.warning("S3 put failed for %s: %s", key, e)


def _is_stale(data: dict, max_age_hours: float) -> bool:
    """Check if cached data is stale based on _cached_at timestamp."""
    ts = data.get("_cached_at")
    if not ts:
        return True
    age = (datetime.now(timezone.utc) - datetime.fromisoformat(ts)).total_seconds() / 3600
    return age > max_age_hours


# ── Company facts (XBRL) ───────────────────────────────────────────────

def get_company_facts(cik: str, force_refresh: bool = False) -> Optional[dict]:
    """Fetch company facts JSON from EDGAR (S3-cached 24h)."""
    s3_key = f"edgar/company_facts/{cik}.json"

    if not force_refresh:
        cached = _s3_get(s3_key)
        if cached and not _is_stale(cached, max_age_hours=24):
            return cached

    time.sleep(0.12)  # SEC rate limit: max 10 req/sec
    try:
        resp = requests.get(
            f"{EDGAR_BASE}/api/xbrl/companyfacts/CIK{cik}.json",
            headers=SEC_HEADERS, timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
        data["_cached_at"] = datetime.now(timezone.utc).isoformat()
        _s3_put(s3_key, data)
        return data
    except Exception as e:
        logger.warning("Company facts fetch failed for CIK %s: %s", cik, e)
        return None


def get_submissions(cik: str, force_refresh: bool = False) -> Optional[dict]:
    """Fetch submissions/filings list (S3-cached 24h)."""
    s3_key = f"edgar/submissions/{cik}.json"

    if not force_refresh:
        cached = _s3_get(s3_key)
        if cached and not _is_stale(cached, max_age_hours=24):
            return cached

    time.sleep(0.12)
    try:
        resp = requests.get(
            f"{EDGAR_BASE}/submissions/CIK{cik}.json",
            headers=SEC_HEADERS, timeout=30,
        )
        resp.raise_for_status()
        data = resp.json()
        data["_cached_at"] = datetime.now(timezone.utc).isoformat()
        _s3_put(s3_key, data)
        return data
    except Exception as e:
        logger.warning("Submissions fetch failed for CIK %s: %s", cik, e)
        return None


# ── XBRL concept extraction ─────────────────────────────────────────────

# Map common XBRL tags to our field names
_INCOME_TAGS = {
    # Banks (e.g. JPM) report headline "total net revenue" as RevenuesNetOfInterestExpense;
    # no non-bank uses that tag, so listing it first is safe.
    "revenue": ["RevenuesNetOfInterestExpense", "Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax", "SalesRevenueNet", "RevenueFromContractWithCustomerIncludingAssessedTax"],
    "gross_profit": ["GrossProfit"],
    "operating_income": ["OperatingIncomeLoss"],
    # ProfitLoss (consolidated, incl. noncontrolling interests) is the last
    # resort: AEIS stopped tagging NetIncomeLoss after Q2 2025 and tags only
    # ProfitLoss, so every later quarter showed net income "—". Per period,
    # NetIncomeLoss still wins whenever it is reported.
    "net_income": ["NetIncomeLoss", "NetIncomeLossAvailableToCommonStockholdersBasic", "ProfitLoss"],
    "eps_basic": ["EarningsPerShareBasic"],
    "eps_diluted": ["EarningsPerShareDiluted"],
    "shares_basic": ["WeightedAverageNumberOfSharesOutstandingBasic"],
    "shares_diluted": ["WeightedAverageNumberOfDilutedSharesOutstanding"],
    "rd_expense": ["ResearchAndDevelopmentExpense"],
    "sga_expense": ["SellingGeneralAndAdministrativeExpense"],
    "ebitda": ["EarningsBeforeInterestTaxesDepreciationAndAmortization"],
}

_BALANCE_TAGS = {
    "total_assets": ["Assets"],
    "current_assets": ["AssetsCurrent"],
    "cash_and_equivalents": ["CashAndCashEquivalentsAtCarryingValue", "CashCashEquivalentsAndShortTermInvestments"],
    "total_liabilities": ["Liabilities"],
    "current_liabilities": ["LiabilitiesCurrent"],
    "long_term_debt": ["LongTermDebt", "LongTermDebtNoncurrent"],
    "stockholders_equity": ["StockholdersEquity", "StockholdersEquityAttributableToParent"],
    "retained_earnings": ["RetainedEarningsAccumulatedDeficit"],
    "goodwill": ["Goodwill"],
    "intangible_assets": ["FiniteLivedIntangibleAssetsNet", "IntangibleAssetsNetExcludingGoodwill"],
}

# Per-period fallbacks when no primary tag reports the period. Banks file an
# unclassified balance sheet with their own tags: JPM's last
# CashAndCashEquivalentsAtCarryingValue fact is 2018 and its last LongTermDebt
# fact is 2014, so cash and long-term debt came out blank for every recent
# period. Each source is a tuple of tags that must ALL report the period and
# are summed (bank cash = cash and due from banks + interest-bearing deposits
# with banks, which equals the cash-flow statement's cash total for JPM).
# Fed funds purchased / repos are secured funding, not debt, and are not used.
_BALANCE_FALLBACKS: dict[str, list[tuple[str, ...]]] = {
    "cash_and_equivalents": [
        ("CashAndDueFromBanks", "InterestBearingDepositsInBanks"),
        ("CashCashEquivalentsRestrictedCashAndRestrictedCashEquivalents",),
        ("CashAndDueFromBanks",),
    ],
    "long_term_debt": [
        ("LongTermDebtAndCapitalLeaseObligationsIncludingCurrentMaturities",),
        ("LongTermDebtAndCapitalLeaseObligations",),
    ],
}

_CASHFLOW_TAGS = {
    "operating_cash_flow": ["NetCashProvidedByUsedInOperatingActivities"],
    "investing_cash_flow": ["NetCashProvidedByUsedInInvestingActivities"],
    "financing_cash_flow": ["NetCashProvidedByUsedInFinancingActivities"],
    "capital_expenditures": [
        "PaymentsToAcquirePropertyPlantAndEquipment",
        "PaymentsToAcquireProductiveAssets",
        "PaymentsToAcquirePropertyPlantAndEquipmentAndIntangibleAssets",
    ],
    "dividends_paid": ["PaymentsOfDividends", "PaymentsOfDividendsCommonStock"],
    "share_repurchases": ["PaymentsForRepurchaseOfCommonStock"],
}

# Used only to derive EBITDA (= operating income + D&A) when no EBITDA tag exists.
_DA_TAGS = ["DepreciationDepletionAndAmortization", "DepreciationAndAmortization", "DepreciationAmortizationAndAccretionNet"]

# Bump when parsing changes so rows stored by an older parser get re-synced.
PARSER_VERSION = 5  # 3: bank revenue tag + period discovery from revenue ∪ net income; 4: bank cash/debt fallbacks; 5: ProfitLoss net-income fallback

_QUARTER_DAYS = (75, 105)
_ANNUAL_DAYS = (340, 390)


def _days(entry: dict) -> Optional[int]:
    start, end = entry.get("start"), entry.get("end")
    if not start or not end:
        return None
    try:
        return (datetime.strptime(end, "%Y-%m-%d") - datetime.strptime(start, "%Y-%m-%d")).days
    except ValueError:
        return None


def _extract_concept(facts_data: dict, tags: list[str], unit: str = "USD") -> list[dict]:
    """All entries for a concept, MERGED across alias tags.

    Companies switch tags over the years (NVDA capex moved from
    PaymentsToAcquirePropertyPlantAndEquipment to PaymentsToAcquireProductiveAssets),
    so stopping at the first tag that exists silently drops recent periods.
    Earlier tags win when two tags report the same (start, end).
    """
    us_gaap = facts_data.get("facts", {}).get("us-gaap", {})
    merged: dict[tuple, dict] = {}
    for priority, tag in enumerate(tags):
        for e in us_gaap.get(tag, {}).get("units", {}).get(unit, []):
            key = (e.get("start"), e.get("end"))
            cur = merged.get(key)
            if cur is None or (cur["_p"] == priority and e.get("filed", "") > cur.get("filed", "")):
                merged[key] = {**e, "_p": priority}
    return list(merged.values())


def _latest(entries: list[dict]) -> Optional[dict]:
    return max(entries, key=lambda e: e.get("filed", "")) if entries else None


def _in_range(entry: dict, bounds: tuple[int, int]) -> bool:
    d = _days(entry)
    return d is not None and bounds[0] <= d <= bounds[1]


def _duration_value(entries: list[dict], period_end: str, is_annual: bool, allow_ytd_diff: bool = True) -> Optional[float]:
    """Value covering exactly the period: a full year for 10-K, ~3 months for 10-Q.

    10-Qs report both the 3-month value and the year-to-date total with the same
    end date; picking by end date alone returned YTD sums (NVDA "Q2" revenue
    $177.84B instead of $96.22B). Cash-flow statements are YTD-only, so a quarter
    is derived as YTD(this quarter) − YTD(previous quarter) with the same start.
    """
    bounds = _ANNUAL_DAYS if is_annual else _QUARTER_DAYS
    at_end = [e for e in entries if e.get("end") == period_end and _days(e) is not None]
    direct = _latest([e for e in at_end if _in_range(e, bounds)])
    if direct:
        return direct["val"]
    if is_annual or not allow_ytd_diff:
        return None
    end_dt = datetime.strptime(period_end, "%Y-%m-%d")
    for ytd in sorted((e for e in at_end if _days(e) > bounds[1]), key=lambda e: e.get("filed", ""), reverse=True):
        prior = [
            e for e in entries
            if e.get("start") == ytd.get("start") and e.get("end") and e["end"] < period_end
            and 0 < (end_dt - datetime.strptime(e["end"], "%Y-%m-%d")).days <= bounds[1]
        ]
        p = _latest(prior)
        if p is not None:
            return ytd["val"] - p["val"]
    return None


def _value_for(entries: list[dict], period_end: str, is_annual: bool, allow_ytd_diff: bool = True) -> Optional[float]:
    """Duration concepts (income/cash flow) vs instant concepts (balance sheet)."""
    if not entries:
        return None
    if any(e.get("start") for e in entries):
        return _duration_value(entries, period_end, is_annual, allow_ytd_diff)
    m = _latest([e for e in entries if e.get("end") == period_end])
    return m["val"] if m else None


def _fmt(value, unit="USD") -> Optional[str]:
    """Serialize a numeric value + unit to JSON string for DB storage."""
    if value is None:
        return None
    return json.dumps({"value": value, "unit": unit, "pv": PARSER_VERSION})


def stored_parser_version(row) -> int:
    """Parser version that produced a FinancialStatement row (0 = before versioning)."""
    for field in ("revenue", "net_income", "total_assets", "operating_cash_flow"):
        raw = getattr(row, field, None)
        if raw:
            try:
                return int(json.loads(raw).get("pv", 0))
            except Exception:
                return 0
    return 0


def _discover_periods(facts_data: dict) -> list[dict]:
    """Reporting periods labelled with SEC's own fiscal year/period.

    The earliest filing reporting a period end is the filing *for* that period,
    so its fy/fp are the correct labels (later filings restate it as a
    comparative under their own fy). Calendar-month quarters mislabelled
    non-calendar fiscal years (NVDA FY ends late January).
    """
    # Raw entries (every filing's copy), NOT the de-duplicated merge: we need the
    # original filing's fy/fp, which comparatives in later filings overwrite.
    us_gaap = facts_data.get("facts", {}).get("us-gaap", {})
    def _raw(tags):
        return [e for t in tags for e in us_gaap.get(t, {}).get("units", {}).get("USD", [])]
    # Union with net income: a company's revenue tag can stop years before its
    # latest filing (JPM's generic "Revenues" ended 2014 in some filings), which
    # previously made a 12-year-old quarter look like the newest one.
    entries = _raw(_INCOME_TAGS["revenue"]) + _raw(_INCOME_TAGS["net_income"])
    first: dict[tuple, dict] = {}
    for e in entries:
        form = (e.get("form") or "").replace("/A", "")
        if form == "10-K":
            if e.get("fp") != "FY" or not _in_range(e, _ANNUAL_DAYS):
                continue
        elif form == "10-Q":
            if not _in_range(e, (_QUARTER_DAYS[0], 300)):  # quarter or YTD
                continue
        else:
            continue
        key = (e["end"], form)
        if key not in first or e.get("filed", "") < first[key].get("filed", ""):
            first[key] = e

    # Fiscal-year-end month of the company, from its 10-K period ends (newest wins).
    ks = sorted(end for (end, form) in first if form == "10-K")
    fye = _fiscal_month(ks[-1]) if ks else None

    periods: dict[str, dict] = {}
    # Oldest period first: when two period ends map to one label the earlier one
    # keeps SEC's label and the later one is relabelled from its dates (below).
    for (end, form), e in sorted(first.items(), key=lambda kv: (kv[0][0], kv[0][1])):
        fy = int(e.get("fy") or end[:4])
        fp = e.get("fp") or ""
        derived = _derived_quarter(end, fye) if form == "10-Q" else None
        if form == "10-K":
            label, fq = f"{fy}-FY", None
        elif len(fp) == 2 and fp[0] == "Q" and fp[1] in "123":
            fq = int(fp[1])
            label = f"{fy}-Q{fq}"
            # SEC's fy/fp come from the filing's own cover page and are sometimes
            # off by a year: Oracle's quarter ended 2026-08-31 is labelled fy 2026
            # Q1 like the one ended 2025-08-31, and keeping both under one label
            # dropped the newer one. A label already taken by another period end is
            # replaced by the one derived from the dates.
            if label in periods and periods[label]["period_end_date"] != end and derived:
                fy, fq = derived
                label = f"{fy}-Q{fq}"
        elif derived:
            # fp is not Q1-Q3 on a 10-Q (BXP's 10-Qs say fp "FY"): the quarter is
            # the number of months since the fiscal year end, which is a date
            # fact, not a guess.
            fy, fq = derived
            label = f"{fy}-Q{fq}"
        else:
            continue
        if label in periods:
            continue
        periods[label] = {
            "period": label, "fiscal_year": fy, "fiscal_quarter": fq,
            "form": form, "period_end_date": end, "filed_date": e.get("filed", ""),
        }
    return sorted(periods.values(), key=lambda p: p["period_end_date"], reverse=True)


def _fiscal_month(end: str) -> tuple[int, int]:
    """(year, month) of the month a fiscal period closes in. A 52/53-week period
    can end a few days into the next calendar month (Jan 2 closes December)."""
    d = datetime.strptime(end, "%Y-%m-%d")
    y, m = d.year, d.month
    if d.day <= 10:
        y, m = (y - 1, 12) if m == 1 else (y, m - 1)
    return y, m


def _derived_quarter(end: str, fye: Optional[tuple[int, int]]) -> Optional[tuple[int, int]]:
    """(fiscal_year, quarter 1-3) for a 10-Q period end, from the fiscal year end
    month. fiscal_year is the calendar year the fiscal year ends in (the
    convention SEC uses for NVDA / ORCL / TTWO). None when the month is not 3, 6
    or 9 months after the year end."""
    if fye is None:
        return None
    y, m = _fiscal_month(end)
    k = (m - fye[1]) % 12
    if k not in (3, 6, 9):
        return None
    return y + (m + (12 - k) - 1) // 12, k // 3


def _fallback_value(field: str, series, period_end: str, is_annual: bool) -> Optional[float]:
    """First fallback source (see _BALANCE_FALLBACKS) whose tags all report the period."""
    for source in _BALANCE_FALLBACKS.get(field, ()):
        parts = [_value_for(series([tag]), period_end, is_annual) for tag in source]
        if parts and all(p is not None for p in parts):
            return sum(parts)
    return None


def parse_financials(facts_data: dict, cik: str, symbol_id: int, ticker: str) -> list[dict]:
    """
    Parse EDGAR company_facts JSON into a list of FinancialStatement dicts.
    Returns up to 20 most recent periods (mix of annual + quarterly).
    """
    periods = _discover_periods(facts_data)[:20]

    series_cache: dict[tuple, list[dict]] = {}

    def series(tags: list[str], unit: str = "USD") -> list[dict]:
        key = (tuple(tags), unit)
        if key not in series_cache:
            series_cache[key] = _extract_concept(facts_data, tags, unit)
        return series_cache[key]

    def unit_for(field: str) -> str:
        if field in ("eps_basic", "eps_diluted"):
            return "USD/shares"
        if field in ("shares_basic", "shares_diluted"):
            return "shares"
        return "USD"

    results = []
    for p in periods:
        end = p["period_end_date"]
        annual = p["form"] == "10-K"
        row = {"cik": cik, "symbol_id": symbol_id, **p}
        vals: dict[str, Optional[float]] = {}

        for field, tags in _INCOME_TAGS.items():
            unit = unit_for(field)
            # Per-share and share-count values are not additive: never derive
            # a quarter by subtracting year-to-date figures.
            additive = unit == "USD"
            vals[field] = _value_for(series(tags, unit), end, annual, allow_ytd_diff=additive)
            row[field] = _fmt(vals[field], unit)

        for field, tags in _BALANCE_TAGS.items():
            vals[field] = _value_for(series(tags), end, annual)
            if vals[field] is None:
                vals[field] = _fallback_value(field, series, end, annual)
            row[field] = _fmt(vals[field])

        for field, tags in _CASHFLOW_TAGS.items():
            vals[field] = _value_for(series(tags), end, annual)
            row[field] = _fmt(vals[field])

        # EBITDA = operating income + D&A when the company doesn't tag EBITDA
        if vals.get("ebitda") is None and vals.get("operating_income") is not None:
            da = _value_for(series(_DA_TAGS), end, annual)
            if da is not None:
                row["ebitda"] = _fmt(vals["operating_income"] + da)

        ocf, capex = vals.get("operating_cash_flow"), vals.get("capital_expenditures")
        row["free_cash_flow"] = _fmt(ocf - capex) if ocf is not None and capex is not None else None

        results.append(row)

    return results


# ── Combined filings (co-registrants) ──────────────────────────────────

_PERIODIC = ("10-K", "10-Q")


def filing_registrants(cik: str, accession: str) -> list[str]:
    """CIKs of every registrant on one filing (zero-padded), from the filing's
    SGML header on www.sec.gov. Empty when it cannot be read."""
    acc_nodash = accession.replace("-", "")
    time.sleep(0.12)
    try:
        resp = requests.get(
            f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc_nodash}/{accession}.hdr.sgml",
            headers=SEC_HEADERS, timeout=20)
        resp.raise_for_status()
        return [c.zfill(10) for c in re.findall(r"<CIK>\s*(\d+)", resp.text)]
    except Exception as e:
        logger.warning("Registrants fetch failed for %s: %s", accession, e)
        return []


def _usgaap_entries(facts_data: dict):
    for tag, body in facts_data.get("facts", {}).get("us-gaap", {}).items():
        for unit, es in body.get("units", {}).items():
            for e in es:
                yield tag, unit, e


def missing_periodic_accessions(facts_data: dict, submissions_data: Optional[dict], limit: int = 4) -> list[dict]:
    """10-K / 10-Q filings that SEC's submissions list but that carry no fact in
    this company's companyfacts, and are newer than the newest filing that does."""
    recent = ((submissions_data or {}).get("filings") or {}).get("recent") or {}
    forms, accs, dates = recent.get("form", []), recent.get("accessionNumber", []), recent.get("filingDate", [])
    have = set()
    newest = ""
    for _tag, _unit, e in _usgaap_entries(facts_data):
        have.add(e.get("accn"))
        if e.get("form") in _PERIODIC and e.get("filed", "") > newest:
            newest = e["filed"]
    out = []
    for i, form in enumerate(forms):
        if form in _PERIODIC and i < len(accs) and i < len(dates) and accs[i] not in have and dates[i] > newest:
            out.append({"accession": accs[i], "form": form, "filed": dates[i]})
    return sorted(out, key=lambda x: x["filed"])[-limit:]


def merge_coregistrant_facts(facts_data: dict, submissions_data: Optional[dict], cik: str, *,
                             fetch_facts=None, registrants=None) -> list[dict]:
    """Add the facts of combined filings that SEC filed under a co-registrant's CIK.

    Utilities, REITs with an operating partnership and similar issuers file one
    10-Q for several registrants. SEC's companyfacts then holds the parent's
    figures for the newer filings under ANOTHER registrant's CIK: NextEra's
    2026 Q2/Q3 10-Qs sit under Florida Power & Light (CIK 37634), Prologis's
    under Prologis, L.P. (1045610), Duke's under Duke Energy Progress (17797).
    Reading only the issuer's own CIK stops at the last filing SEC attributed to it.

    Only entries of the missing accession are taken, and only when the
    co-registrant's figures reconcile with ours: the target filing repeats prior
    periods, so >= 3 of those must exist in both files and (almost) all must be
    equal. Otherwise nothing is merged. Returns what was merged."""
    fetch_facts = fetch_facts or get_company_facts
    registrants = registrants or filing_registrants
    merged: list[dict] = []
    todo = missing_periodic_accessions(facts_data, submissions_data)
    if not todo:
        return merged
    ours: dict[tuple, float] = {}
    for tag, unit, e in _usgaap_entries(facts_data):
        ours[(tag, unit, e.get("start"), e.get("end"))] = e.get("val")
    own = str(cik).zfill(10)
    for item in todo:
        for other in registrants(own, item["accession"]):
            if other == own:
                continue
            co = fetch_facts(other)
            if not co:
                continue
            take = [(t, u, e) for t, u, e in _usgaap_entries(co) if e.get("accn") == item["accession"]]
            same = diff = 0
            for t, u, e in take:
                k = (t, u, e.get("start"), e.get("end"))
                if k in ours:
                    if abs((ours[k] or 0) - (e.get("val") or 0)) <= 1e-6 * max(1.0, abs(ours[k] or 0)):
                        same += 1
                    else:
                        diff += 1
            ok = bool(take) and same >= 3 and diff <= 0.05 * (same + diff)
            del co
            if not ok:
                logger.info("co-registrant %s of %s: %d facts for %s, %d match / %d differ: not merged",
                            other, own, len(take), item["accession"], same, diff)
                continue
            body = facts_data.setdefault("facts", {}).setdefault("us-gaap", {})
            for t, u, e in take:
                body.setdefault(t, {}).setdefault("units", {}).setdefault(u, []).append(dict(e))
            merged.append({**item, "from_cik": other, "facts": len(take), "reconciled": same})
            logger.info("merged %d facts of %s from co-registrant %s into CIK %s", len(take), item["accession"], other, own)
            break
    return merged


# ── Company overview extraction ────────────────────────────────────────

def parse_company_overview(facts_data: dict, submissions_data: dict, cik: str) -> dict:
    """Extract company overview from company_facts + submissions."""
    entity = facts_data.get("entityName", "")

    sic = str(submissions_data.get("sic", "") or "")
    sic_desc = submissions_data.get("sicDescription", "")
    state = submissions_data.get("stateOfIncorporation", "")
    fy_end = submissions_data.get("fiscalYearEnd", "")
    ein = submissions_data.get("ein", "")
    category = submissions_data.get("category", "")

    return {
        "cik": cik,
        "company_name": entity,
        "sic": sic,
        "sic_description": sic_desc,
        "state_of_incorporation": state,
        "fiscal_year_end": fy_end,
        "ein": ein,
        "category": category,
    }


# ── Filing list extraction ─────────────────────────────────────────────

def parse_filings_list(submissions_data: dict, form_types: list[str] = None, limit: int = 20) -> list[dict]:
    """Extract recent filings from submissions JSON."""
    if form_types is None:
        form_types = ["10-K", "10-Q", "8-K", "10-K/A", "10-Q/A"]

    recent = submissions_data.get("filings", {}).get("recent", {})
    if not recent:
        return []

    forms = recent.get("form", [])
    dates = recent.get("filingDate", [])
    accessions = recent.get("accessionNumber", [])
    descriptions = recent.get("primaryDocument", [])
    period_ends = recent.get("reportDate", [])

    filings = []
    for i, form in enumerate(forms):
        if form not in form_types:
            continue
        acc = accessions[i].replace("-", "") if i < len(accessions) else ""
        cik_padded = submissions_data.get("cik", "").zfill(10)
        edgar_url = f"https://www.sec.gov/Archives/edgar/data/{int(cik_padded)}/{acc}/{descriptions[i] if i < len(descriptions) else ''}" if acc else ""

        filings.append({
            "form_type": form,
            "filing_date": dates[i] if i < len(dates) else "",
            "period_end_date": period_ends[i] if i < len(period_ends) else "",
            "accession_number": accessions[i] if i < len(accessions) else "",
            "url": edgar_url,
            "description": f"{form} — {dates[i] if i < len(dates) else ''}",
        })
        if len(filings) >= limit:
            break

    return filings


# ── AI filing insights ─────────────────────────────────────────────────
# Moved to app.services.stock_insights (structured, validated document).


# ── Main sync function ─────────────────────────────────────────────────

def sync_edgar_data(ticker: str, db: Session, force_refresh: bool = False) -> dict:
    """
    Full sync: fetch CIK → company facts → submissions → parse → upsert DB.
    Returns {"status": "ok"|"error", "message": str, "cik": str|None}
    """
    from app.models.edgar import CompanyEDGAR, FinancialStatement
    from app.models.symbol import Symbol
    from sqlalchemy import select

    # 1. Resolve symbol — Symbol model uses .symbol column (not .ticker)
    symbol = db.query(Symbol).filter(Symbol.symbol == ticker.upper()).first()
    if not symbol:
        return {"status": "error", "message": f"Symbol {ticker} not found in DB"}

    # 2. Get CIK
    cik = get_cik(ticker)
    if not cik:
        return {"status": "error", "message": f"CIK not found for {ticker}"}

    # 3. Fetch data
    facts_data = get_company_facts(cik, force_refresh=force_refresh)
    submissions_data = get_submissions(cik, force_refresh=force_refresh)

    if not facts_data:
        return {"status": "error", "message": f"Could not fetch EDGAR data for {ticker}"}
    try:
        merged = merge_coregistrant_facts(facts_data, submissions_data, cik)
    except Exception as e:  # noqa: BLE001 (the issuer's own facts are still good)
        logger.warning("co-registrant merge failed for %s: %s", ticker, e)
        merged = []

    # 4. Upsert CompanyEDGAR
    overview = parse_company_overview(facts_data, submissions_data or {}, cik)
    company_edgar = db.query(CompanyEDGAR).filter(CompanyEDGAR.symbol_id == symbol.id).first()
    if company_edgar is None:
        # company_edgar.cik is unique, so share classes of one filer (GOOG /
        # GOOGL, BRK.A / BRK.B, FOX / FOXA) share the row the first class
        # created; inserting a second one failed with UniqueViolation and the
        # Research page returned 503 for GOOGL (2026-11-27). Reuse it.
        company_edgar = db.query(CompanyEDGAR).filter(CompanyEDGAR.cik == cik).first()
    if company_edgar:
        for k, v in overview.items():
            setattr(company_edgar, k, v)
    else:
        company_edgar = CompanyEDGAR(symbol_id=symbol.id, **overview)
        db.add(company_edgar)

    # 5. Parse + upsert financial statements
    financial_rows = parse_financials(facts_data, cik, symbol.id, ticker)
    upserted = 0
    if financial_rows:
        # Replace, don't merge: period labels can change between parser versions
        # (calendar → fiscal quarters), and stale labels would linger as duplicates.
        db.query(FinancialStatement).filter(FinancialStatement.symbol_id == symbol.id).delete(synchronize_session=False)
        for row in financial_rows:
            db.add(FinancialStatement(**row))
            upserted += 1

    db.commit()
    logger.info("Synced EDGAR data for %s: CIK=%s, %d periods, %d new", ticker, cik, len(financial_rows), upserted)
    return {"status": "ok", "cik": cik, "periods": len(financial_rows), "new_records": upserted,
            "coregistrant_merged": merged}
