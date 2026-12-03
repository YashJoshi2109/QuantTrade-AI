"""OpenFIGI mapping: CUSIP (and ticker) -> FIGI, share-class FIGI, security type.

API (documentation read 2026-12-02, https://www.openfigi.com/api/documentation):

* ``POST https://api.openfigi.com/v3/mapping`` with a JSON array of jobs.
* Limits per 60-second window, per API key or per IP without one:
  without a key 25 requests and 10 jobs per request; with a key 250 requests and
  100 jobs per request.  HTTP 429 carries ``retry-after`` (seconds); every
  response carries ``ratelimit-remaining`` and ``ratelimit-reset``.  HTTP 413
  means too many jobs in one request.  500/503: retry with exponential backoff.
* The key is sent in the ``X-OPENFIGI-APIKEY`` header.  It is read from the
  ``OPENFIGI_API_KEY`` environment variable (or passed in) and is never written to
  the cache, a log line, an exception message or ``repr``.
* Only listed equities are returned unless ``includeUnlistedEquities`` is true, so
  every job sets it: delisted securities are the point of this layer.

Observed on live requests (2026-12-02):

* a CUSIP that starts with a letter (CINS) maps only under ``ID_CINS``;
* a CUSIP with a wrong check digit is answered ``Invalid idValue format.``, so
  those are rejected locally and never sent;
* without an exchange filter one CUSIP returns hundreds of FIGIs (one per trading
  venue) under one share-class FIGI; with ``exchCode: "US"`` it returns the US
  composite.  Jobs therefore ask for ``US`` by default;
* a whole request can come back as a single error object instead of one result per
  job.  The batch is then split in two and retried, down to single jobs;
* ``ticker`` is the security's latest ticker (a company delisted in 2008 comes
  back under its later pink-sheet symbol), not the ticker it traded under earlier.

Point in time
-------------
A mapping is what OpenFIGI said at ``fetched_at``.  It is identity resolution
only: which FIGI a CUSIP denotes.  It is never evidence that a security existed,
was listed, or traded under ``openfigi_ticker`` on an earlier date.  Every row has
``available_at = fetched_at`` and ``pit_safe = False``; the as-of read APIs in
``data.ingestion.security_lists`` enforce the rule.

Ambiguity is reported, never resolved: a job whose results span more than one
composite FIGI or more than one share-class FIGI gets ``mapping_status =
ambiguous`` with every candidate in ``candidates`` and no chosen identifier.

Cache: one JSON file per job under ``cache_dir`` (key = sha256 of the job).
Answers, including "no identifier found", are cached; transport and API errors
are not.  ``cache_ttl_days`` (0 = keep forever) bounds how long an answer is reused.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import random
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

import pandas as pd

from data.providers.base import IdentifierMappingProvider
from data.providers.http_retry import RetryExhausted, RetryPolicy, SlidingWindowLimiter, request_with_retry
from data.providers.identifiers.cusip import CUSIP_OK, is_cins, normalize_cusip, validate_cusip

log = logging.getLogger(__name__)

MAPPING_URL = "https://api.openfigi.com/v3/mapping"
API_KEY_ENV = "OPENFIGI_API_KEY"
API_KEY_HEADER = "X-OPENFIGI-APIKEY"
SOURCE = "openfigi"

# (requests per window, jobs per request), keyed by "has an API key"
LIMITS: Dict[bool, Tuple[int, int]] = {False: (25, 10), True: (250, 100)}
WINDOW_S = 60.0

STATUS_MAPPED = "mapped"
STATUS_AMBIGUOUS = "ambiguous"
STATUS_UNMAPPED = "unmapped"
STATUS_INVALID = "invalid_identifier"
STATUS_ERROR = "error"

MAPPING_COLUMNS = [
    "cusip", "id_type", "id_value", "mapping_status", "mapping_reason", "figi", "composite_figi",
    "share_class_figi", "openfigi_ticker", "openfigi_name", "openfigi_exch_code",
    "openfigi_security_type", "openfigi_security_type2", "openfigi_market_sector", "n_candidates",
    "candidates", "fetched_at", "available_at", "pit_safe", "source",
]
# Columns that identify a security.  Everything else OpenFIGI returns describes its
# state when fetched and must not be read as history.
IDENTITY_COLUMNS = ["figi", "composite_figi", "share_class_figi"]
NON_PIT_COLUMNS = ["openfigi_ticker", "openfigi_name", "openfigi_exch_code", "openfigi_security_type",
                   "openfigi_security_type2", "openfigi_market_sector"]


class OpenFIGIError(RuntimeError):
    """The mapping API refused the request (bad key, bad payload) or stayed unavailable."""


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _job_key(job: Dict[str, Any]) -> str:
    return hashlib.sha256(json.dumps(job, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def collapse_result(result: Dict[str, Any]) -> Dict[str, Any]:
    """One job's API answer -> status, reason and (only when unambiguous) identifiers."""
    out: Dict[str, Any] = {c: None for c in IDENTITY_COLUMNS + NON_PIT_COLUMNS}
    out.update(mapping_status=STATUS_ERROR, mapping_reason="", n_candidates=0, candidates="[]")
    if "data" not in result:
        message = str(result.get("warning") or result.get("error") or "empty response")
        if "warning" in result:                       # documented: present when no FIGI is found
            out.update(mapping_status=STATUS_UNMAPPED, mapping_reason=message)
        elif "invalid idvalue" in message.lower():
            out.update(mapping_status=STATUS_INVALID, mapping_reason=message)
        else:
            out.update(mapping_status=STATUS_ERROR, mapping_reason=message)
        return out
    data = [d for d in (result.get("data") or []) if isinstance(d, dict) and d.get("figi")]
    out["n_candidates"] = len(data)
    out["candidates"] = json.dumps(
        [{k: d.get(k) for k in ("figi", "compositeFIGI", "shareClassFIGI", "ticker", "exchCode", "name",
                                "securityType", "marketSector")} for d in data[:50]], sort_keys=True)
    if not data:
        out.update(mapping_status=STATUS_UNMAPPED, mapping_reason="empty data")
        return out
    composites = sorted({d.get("compositeFIGI") or d["figi"] for d in data})
    share_classes = sorted({d["shareClassFIGI"] for d in data if d.get("shareClassFIGI")})
    if len(composites) > 1 or len(share_classes) > 1:
        out.update(mapping_status=STATUS_AMBIGUOUS,
                   mapping_reason=f"{len(composites)} composite FIGIs, {len(share_classes)} share-class FIGIs")
        return out
    # One composite: describe it by its composite-level row when present.
    best = next((d for d in data if d["figi"] == composites[0]), data[0])
    out.update(
        mapping_status=STATUS_MAPPED, mapping_reason="",
        figi=best["figi"], composite_figi=composites[0],
        share_class_figi=share_classes[0] if share_classes else None,
        openfigi_ticker=best.get("ticker"), openfigi_name=best.get("name"),
        openfigi_exch_code=best.get("exchCode"), openfigi_security_type=best.get("securityType"),
        openfigi_security_type2=best.get("securityType2"), openfigi_market_sector=best.get("marketSector"),
    )
    return out


class OpenFIGIProvider(IdentifierMappingProvider):
    name = SOURCE

    def __init__(
        self,
        cache_dir: Optional[str] = None,
        api_key: Optional[str] = None,
        exch_code: Optional[str] = "US",
        include_unlisted: bool = True,
        max_retries: int = 5,
        timeout: float = 30.0,
        cache_ttl_days: float = 0.0,
        rate_safety: float = 0.8,
        session: Any = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
        now: Callable[[], datetime] = _utcnow,
        rng: Optional[random.Random] = None,
    ) -> None:
        self.cache_dir = Path(cache_dir) if cache_dir else None
        self._api_key = (api_key if api_key is not None else os.getenv(API_KEY_ENV, "")).strip() or None
        self.exch_code = exch_code
        self.include_unlisted = include_unlisted
        self.timeout = timeout
        self.cache_ttl_days = cache_ttl_days
        self.policy = RetryPolicy(max_attempts=max(1, max_retries))
        max_requests, self.max_jobs = LIMITS[self.authenticated]
        self.limiter = SlidingWindowLimiter(max(1, int(max_requests * rate_safety)), WINDOW_S, clock=clock, sleep=sleep)
        self._session = session
        self._sleep = sleep
        self._now = now
        self._rng = rng
        self.requests_sent = 0
        self.cache_hits = 0

    def __repr__(self) -> str:      # never the key
        return (f"OpenFIGIProvider(authenticated={self.authenticated}, max_jobs={self.max_jobs}, "
                f"exch_code={self.exch_code!r})")

    @property
    def authenticated(self) -> bool:
        return self._api_key is not None

    # -- jobs -------------------------------------------------------------------
    def cusip_job(self, cusip: str) -> Dict[str, Any]:
        job: Dict[str, Any] = {"idType": "ID_CINS" if is_cins(cusip) else "ID_CUSIP", "idValue": cusip}
        if self.exch_code:
            job["exchCode"] = self.exch_code
        if self.include_unlisted:
            job["includeUnlistedEquities"] = True
        return job

    def ticker_job(self, ticker: str) -> Dict[str, Any]:
        job: Dict[str, Any] = {"idType": "TICKER", "idValue": ticker}
        if self.exch_code:
            job["exchCode"] = self.exch_code
        if self.include_unlisted:
            job["includeUnlistedEquities"] = True
        return job

    # -- cache ------------------------------------------------------------------
    def _cache_path(self, job: Dict[str, Any]) -> Optional[Path]:
        if self.cache_dir is None:
            return None
        key = _job_key(job)
        return self.cache_dir / key[:2] / f"{key}.json"

    def _cache_get(self, job: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        path = self._cache_path(job)
        if path is None or not path.exists():
            return None
        try:
            entry = json.loads(path.read_text())
            fetched = datetime.fromisoformat(entry["fetched_at"])
        except (OSError, ValueError, KeyError):
            return None
        if self.cache_ttl_days and (self._now() - fetched).total_seconds() > self.cache_ttl_days * 86400:
            return None
        return entry

    def _cache_put(self, job: Dict[str, Any], result: Dict[str, Any], fetched_at: datetime) -> None:
        path = self._cache_path(job)
        if path is None:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + f".part{os.getpid()}")
        tmp.write_text(json.dumps({"job": job, "result": result, "fetched_at": fetched_at.isoformat()}))
        os.replace(tmp, path)

    # -- network ----------------------------------------------------------------
    def _http(self):
        if self._session is None:
            if os.getenv("APP_ENV", "").lower() == "test":
                raise OpenFIGIError("network access is disabled in tests (inject session=)")
            import requests
            self._session = requests.Session()
        return self._session

    def _send(self, batch: List[Dict[str, Any]]):
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers[API_KEY_HEADER] = self._api_key
        self.limiter.acquire()
        self.requests_sent += 1
        resp = self._http().post(MAPPING_URL, json=batch, headers=headers, timeout=self.timeout)
        # Follow the server's own count as well as ours.
        try:
            if int(resp.headers.get("ratelimit-remaining", "1")) <= 0:
                self.limiter.block_for(float(resp.headers.get("ratelimit-reset", WINDOW_S)))
        except (TypeError, ValueError):
            pass
        return resp

    def _post(self, batch: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Results for ``batch`` in order.  A job the API could not answer gets
        ``{"error": ...}``; an unusable key or payload raises."""
        try:
            resp = request_with_retry(lambda: self._send(batch), policy=self.policy, sleep=self._sleep,
                                      rng=self._rng, label=f"openfigi mapping ({len(batch)} jobs)")
        except RetryExhausted as e:
            raise OpenFIGIError(str(e)) from e
        status = int(resp.status_code)
        if status == 413 and len(batch) > 1:
            return self._split(batch)
        if status == 401:
            raise OpenFIGIError(f"OpenFIGI rejected the API key (HTTP 401); check {API_KEY_ENV}")
        if status != 200:
            raise OpenFIGIError(f"OpenFIGI mapping returned HTTP {status}")
        try:
            body = resp.json()
        except ValueError as e:
            raise OpenFIGIError("OpenFIGI mapping returned a non-JSON body") from e
        if isinstance(body, list) and len(body) == len(batch) and all(isinstance(r, dict) for r in body):
            return body
        if len(batch) > 1:      # one bad job can fail the whole request: isolate it
            log.warning("openfigi: %d jobs answered with %s results; splitting the batch", len(batch),
                        len(body) if isinstance(body, list) else "no")
            return self._split(batch)
        message = body[0].get("error") if isinstance(body, list) and body and isinstance(body[0], dict) else None
        return [{"error": str(message or "unexpected response shape")}]

    def _split(self, batch: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        mid = len(batch) // 2
        return self._post(batch[:mid]) + self._post(batch[mid:])

    # -- public -----------------------------------------------------------------
    def map_jobs(self, jobs: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """``{"result", "fetched_at", "from_cache"}`` per job, in order.  Cached answers
        are reused; the rest go out in batches of at most ``max_jobs``."""
        out: List[Optional[Dict[str, Any]]] = [None] * len(jobs)
        pending: Dict[str, List[int]] = {}
        todo: List[Dict[str, Any]] = []
        for i, job in enumerate(jobs):
            entry = self._cache_get(job)
            if entry is not None:
                self.cache_hits += 1
                out[i] = {"result": entry["result"], "from_cache": True,
                          "fetched_at": datetime.fromisoformat(entry["fetched_at"])}
                continue
            key = _job_key(job)
            if key not in pending:
                pending[key] = []
                todo.append(job)
            pending[key].append(i)
        for start in range(0, len(todo), self.max_jobs):
            batch = todo[start:start + self.max_jobs]
            results = self._post(batch)
            fetched_at = self._now()
            for job, result in zip(batch, results):
                if "data" in result or "warning" in result:
                    self._cache_put(job, result, fetched_at)
                for i in pending[_job_key(job)]:
                    out[i] = {"result": result, "fetched_at": fetched_at, "from_cache": False}
        return [o for o in out if o is not None]

    def _frame(self, ids: List[str], id_types: List[str], answers: Dict[str, Dict[str, Any]],
               local: Dict[str, Dict[str, Any]]) -> pd.DataFrame:
        rows = []
        for value, id_type in zip(ids, id_types):
            if value in local:
                row = dict(local[value])
            else:
                a = answers[value]
                row = collapse_result(a["result"])
                row["fetched_at"] = pd.Timestamp(a["fetched_at"]).tz_convert("UTC").tz_localize(None)
            row.update(cusip=value if id_type != "TICKER" else None, id_type=id_type, id_value=value)
            rows.append(row)
        df = pd.DataFrame(rows, columns=[c for c in MAPPING_COLUMNS if c not in ("available_at", "pit_safe", "source")])
        df["fetched_at"] = pd.to_datetime(df["fetched_at"])
        df["available_at"] = df["fetched_at"]
        df["pit_safe"] = False
        df["source"] = SOURCE
        df["n_candidates"] = df["n_candidates"].fillna(0).astype(int)
        return df[MAPPING_COLUMNS]

    def map_cusips(self, cusips: Iterable[str]) -> pd.DataFrame:
        """One row per distinct CUSIP (``MAPPING_COLUMNS``).  A malformed CUSIP is
        reported as ``invalid_identifier`` without a request."""
        ids = list(dict.fromkeys(normalize_cusip(c) for c in cusips if str(c or "").strip()))
        local: Dict[str, Dict[str, Any]] = {}
        jobs, sent = [], []
        for c in ids:
            check = validate_cusip(c)
            if check != CUSIP_OK:
                row = collapse_result({"error": "not sent"})
                row.update(mapping_status=STATUS_INVALID, mapping_reason=check, fetched_at=pd.NaT)
                local[c] = row
            else:
                jobs.append(self.cusip_job(c))
                sent.append(c)
        answers = dict(zip(sent, self.map_jobs(jobs)))
        return self._frame(ids, ["ID_CINS" if is_cins(c) else "ID_CUSIP" for c in ids], answers, local)

    def map_tickers(self, tickers: Iterable[str]) -> pd.DataFrame:
        """One row per distinct ticker, mapped as it stands today.  A ticker that
        more than one security answers to (reuse after a delisting, several share
        classes) is ``ambiguous``; nothing here says who held the ticker earlier."""
        ids = list(dict.fromkeys(str(t).strip().upper() for t in tickers if str(t or "").strip()))
        answers = dict(zip(ids, self.map_jobs([self.ticker_job(t) for t in ids])))
        return self._frame(ids, ["TICKER"] * len(ids), answers, {})
