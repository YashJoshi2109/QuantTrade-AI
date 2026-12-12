"""Alpaca raw (unadjusted) daily bars for the offline pipeline.

This extends the existing Alpaca integration: the request, auth headers and
``next_page_token`` paging are the shared core in ``app.services.alpaca_rest``
that the web client (``app.services.alpaca_client``) also uses. Nothing in the
web request path imports this module.

Raw only
--------
Every request carries ``adjustment=raw`` explicitly (Alpaca's default is also
raw, but a default can change and a cached response must say what it is). No
method here takes an adjustment argument, and the one place a request is sent
refuses anything else. Split- or dividend-adjusted bars are requested elsewhere
(the web client's backtest path), never through this class.

Provenance
----------
``source_id`` is ``alpaca:<feed>:raw`` (for example ``alpaca:sip:raw``). It is
the ``source`` of every stored bar, so the feed and the adjustment travel with
each row, and an IEX series can never be mistaken for a restatement of a SIP
series: IEX is one exchange (about 2.5% of volume), so its volume, high and low
differ from the consolidated tape and it is a different series, with a
different first-20-bar fingerprint.

Outcomes (see ``data.providers.outcome``)
----------------------------------------
* 200 with bars for the symbol            -> DATA
* 200 with ``bars`` null, empty or without the symbol -> EMPTY_200. Alpaca
  documents no "unknown symbol" answer for the bars endpoint, so an empty 200
  is unresolved and retryable. It is never proof that a security does not exist.
* 404                                     -> NOT_FOUND (not documented for bars; mapped in case it occurs)
* 429 after the bounded waits             -> RATE_LIMITED
* 400 / 401 / 403 / 5xx / transport / malformed body / unfinished paging -> ERROR

A fetch whose paging did not finish is an ERROR, not DATA: a truncated series
must not be stored as if it were complete.

Symbol mapping (``asof``)
-------------------------
Alpaca maps renamed symbols on historical endpoints: ``asof`` (YYYY-MM-DD,
default the current day) is the date on which the requested symbol is
interpreted, and ``asof="-"`` skips the mapping and returns data "by symbol
alone". The value used is recorded with every fetch. What the mapping does for
delisted and reused tickers is not documented; see the experiment matrix in
``data/experiments/alpaca_matrix.py``.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from zoneinfo import ZoneInfo

import pandas as pd

from data.providers.alpaca_http import BARS_PATH, AlpacaMarketDataHttp, PagedResult
from data.providers.base import OHLCVProvider
from data.providers.outcome import FetchResult, FetchStatus

log = logging.getLogger(__name__)

RAW_ADJUSTMENT = "raw"
PRICE_BASIS_RAW = "raw"
# sip = consolidated tape (all US exchanges); iex = one exchange; otc = over-the-counter.
SUPPORTED_FEEDS = ("sip", "iex", "otc")
PAGE_LIMIT = 10000          # documented maximum
ET = ZoneInfo("America/New_York")
_SYMBOL_RE = re.compile(r"^[A-Z0-9][A-Z0-9.\-]{0,15}$")
_ASOF_RE = re.compile(r"^(-|\d{4}-\d{2}-\d{2})$")
_COLS = ["symbol", "date", "open", "high", "low", "close", "volume", "source", "feed", "adjustment"]


_INVALID_SYMBOL_RE = re.compile(r"invalid symbols?:\s*([A-Za-z0-9.,\-\s]+)", re.I)


def _rejected_symbols(status: Optional[int], error: Optional[str], sent: List[str]) -> List[str]:
    """The symbols an HTTP 400 names as invalid, limited to the ones that were sent."""
    if status != 400 or not error:
        return []
    m = _INVALID_SYMBOL_RE.search(str(error))
    if not m:
        return []
    named = {s.strip().upper() for s in m.group(1).replace(" ", ",").split(",") if s.strip()}
    return [s for s in sent if s in named]


class NonRawRequestError(ValueError):
    """Something tried to send a bars request that is not ``adjustment=raw``."""


@dataclass
class AlpacaRawFetch:
    """One fetch: the outcome plus where it came from (never the credentials)."""
    result: FetchResult
    source_id: str
    feed: str
    adjustment: str
    asof: str                               # "vendor-default", "-" or YYYY-MM-DD
    request: Dict[str, Any] = field(default_factory=dict)   # query parameters as sent
    pages: int = 0
    http_requests: int = 0
    pagination_complete: bool = False
    from_cache: bool = False
    cache_path: Optional[str] = None
    responses: List[Any] = field(default_factory=list)      # raw page bodies (DATA only)

    def summary(self) -> dict:
        d = self.result.summary()
        d.update({
            "symbol": self.result.symbol, "source_id": self.source_id, "feed": self.feed,
            "adjustment": self.adjustment, "asof": self.asof, "request": dict(self.request),
            "pages": self.pages, "http_requests": self.http_requests,
            "pagination_complete": self.pagination_complete, "from_cache": self.from_cache,
        })
        if self.result.has_data:
            d["first_bar"] = str(pd.Timestamp(self.result.bars["date"].min()).date())
            d["last_bar"] = str(pd.Timestamp(self.result.bars["date"].max()).date())
        return d


def source_id_for(feed: str) -> str:
    return f"alpaca:{feed}:{RAW_ADJUSTMENT}"


def et_date(ts: str) -> date:
    """Trading date of a daily bar. Alpaca stamps a daily bar with midnight
    Eastern time expressed in UTC (04:00Z or 05:00Z), so the UTC date is right
    only by accident; convert to Eastern."""
    return datetime.fromisoformat(str(ts).replace("Z", "+00:00")).astimezone(ET).date()


class AlpacaRawProvider(OHLCVProvider):
    """Raw daily bars from Alpaca's historical bars endpoint (GET /v2/stocks/bars)."""

    name = "alpaca"
    price_basis = PRICE_BASIS_RAW
    adjustment = RAW_ADJUSTMENT

    def __init__(
        self,
        http: AlpacaMarketDataHttp,
        *,
        feed: str = "sip",
        raw_dir: Optional[str] = None,
        max_pages: int = 20,
        now: Optional[Any] = None,
    ) -> None:
        if feed not in SUPPORTED_FEEDS:
            raise ValueError(f"feed must be one of {SUPPORTED_FEEDS}, got {feed!r}")
        object.__setattr__(self, "http", http)
        object.__setattr__(self, "feed", feed)
        object.__setattr__(self, "raw_dir", Path(raw_dir) if raw_dir else None)
        object.__setattr__(self, "max_pages", int(max_pages))
        object.__setattr__(self, "_now", now or (lambda: datetime.now(timezone.utc)))

    def __setattr__(self, key, value):
        # The raw path cannot be re-pointed at adjusted prices after construction.
        if key in ("price_basis", "adjustment", "feed"):
            raise NonRawRequestError(f"{key} of the raw provider cannot be changed")
        object.__setattr__(self, key, value)

    @classmethod
    def from_app_settings(cls, *, feed: str = "sip", raw_dir: Optional[str] = None, **http_kwargs):
        return cls(AlpacaMarketDataHttp.from_app_settings(**http_kwargs), feed=feed, raw_dir=raw_dir)

    @property
    def source_id(self) -> str:
        return source_id_for(self.feed)

    # ------------------------------------------------------------------
    # Public interface (OHLCVProvider)
    # ------------------------------------------------------------------

    def fetch_daily_bars(self, symbol: str, start_date: str, end_date: str) -> pd.DataFrame:
        """Bars only. An empty frame does not mean the symbol does not exist;
        call ``fetch_daily_bars_result`` for the reason."""
        return self.fetch_daily_bars_result(symbol, start_date, end_date).bars

    def fetch_daily_bars_result(self, symbol: str, start_date: str, end_date: str) -> FetchResult:
        return self.fetch_raw(symbol, start_date, end_date).result

    def fetch_raw(self, symbol: str, start_date: str, end_date: str, *, asof: Optional[str] = None,
                  use_cache: bool = True) -> AlpacaRawFetch:
        """Raw daily bars for ``symbol`` in [start_date, end_date] (trading dates, inclusive).

        ``asof``: None leaves Alpaca's default symbol mapping (the current
        day); "-" skips the mapping; YYYY-MM-DD interprets the symbol on that
        date. Only completed sessions are returned: a range that reaches today
        is cut at yesterday (Eastern), because today's bar is still changing
        and storing it would look like a vendor restatement tomorrow.
        """
        sym = str(symbol or "").strip().upper()
        asof_label = asof if asof is not None else "vendor-default"

        def fail(detail: str, status: FetchStatus = FetchStatus.ERROR, **kw) -> AlpacaRawFetch:
            res = FetchResult(status, self.name, sym or str(symbol), price_basis=self.price_basis,
                              detail=detail, **{k: v for k, v in kw.items() if k in ("http_status",)})
            return AlpacaRawFetch(res, self.source_id, self.feed, RAW_ADJUSTMENT, asof_label,
                                  **{k: v for k, v in kw.items() if k not in ("http_status",)})

        if not _SYMBOL_RE.match(sym):
            return fail(f"symbol {symbol!r} is not a valid request symbol; nothing was requested")
        if asof is not None and not _ASOF_RE.match(asof):
            return fail(f"asof must be '-' or YYYY-MM-DD, got {asof!r}; nothing was requested")
        try:
            start, end = date.fromisoformat(str(start_date)[:10]), date.fromisoformat(str(end_date)[:10])
        except ValueError as e:
            return fail(f"bad date range: {e}; nothing was requested")
        last_complete = self._now().astimezone(ET).date() - timedelta(days=1)
        end = min(end, last_complete)
        if end < start:
            return fail(f"range {start_date}..{end_date} holds no completed session; nothing was requested")

        params = self._bar_params(sym, start, end, asof)
        cache_path = self._cache_path(sym, start, end, asof_label)
        if use_cache and cache_path is not None and cache_path.exists():
            cached = self._load_cache(cache_path, sym, start, end, params)
            if cached is not None:
                cached.asof, cached.cache_path = asof_label, str(cache_path)
                return cached

        paged = self._request_pages(params)
        meta = dict(request=params, pages=len(paged.pages), http_requests=paged.requests,
                    pagination_complete=paged.complete)
        last = paged.last
        if not last.ok:
            code = last.status
            if code == 404:
                return fail(f"HTTP 404: {last.error or 'not found'}", FetchStatus.NOT_FOUND, http_status=404, **meta)
            if code == 429:
                return fail(f"HTTP 429 after bounded waits: {last.error or 'too many requests'}",
                            FetchStatus.RATE_LIMITED, http_status=429, **meta)
            what = f"HTTP {code}: {last.error}" if code else (last.error or "no response")
            if paged.pages:
                what += f" (after {len(paged.pages)} good page(s); partial series discarded)"
            return fail(what, http_status=code, **meta)
        if not paged.complete:
            return fail(f"paging did not finish within {self.max_pages} pages; partial series discarded",
                        http_status=200, **meta)

        try:
            frame, foreign = self._frame(paged.pages, sym, start, end)
        except ValueError as e:
            return fail(f"malformed response: {e}", http_status=200, **meta)
        if foreign:
            return fail(f"response carries bars for {sorted(foreign)} but not for {sym}; refusing to guess",
                        http_status=200, **meta)
        if frame.empty:
            return fail("HTTP 200 with no bars for the symbol; Alpaca does not say why "
                        "(unknown, delisted, no trades in range and wrong feed all look the same)",
                        FetchStatus.EMPTY_200, http_status=200, responses=paged.pages, **meta)

        fetched_at = self._now().astimezone(timezone.utc)
        res = FetchResult(FetchStatus.DATA, self.name, sym, bars=frame, http_status=200,
                          price_basis=self.price_basis, fetched_at=fetched_at,
                          detail=f"feed={self.feed} adjustment={RAW_ADJUSTMENT} asof={asof_label}")
        out = AlpacaRawFetch(res, self.source_id, self.feed, RAW_ADJUSTMENT, asof_label,
                             responses=paged.pages, **meta)
        if cache_path is not None:
            self._write_cache(cache_path, out)
            out.cache_path = str(cache_path)
        return out

    def fetch_raw_many(self, symbols: List[str], start_date: str, end_date: str, *,
                       asof: Optional[str] = None) -> Dict[str, AlpacaRawFetch]:
        """Raw daily bars for several symbols in ONE paged request (bulk backfill).

        The bars endpoint takes a comma-separated ``symbols`` list; ``limit``
        (10,000) then counts bars across all symbols and ``next_page_token``
        continues the same list, so many short histories cost far fewer calls
        than one request each. ``asof`` is one value per request: every symbol
        here is interpreted on the same date.

        The same rules as ``fetch_raw``: ``adjustment=raw`` through
        ``_request_pages`` (the only place a request is sent), completed
        sessions only, and a truncated answer is never stored. Outcomes stay
        distinguishable per symbol:

        * a symbol with bars                       -> DATA
        * a symbol absent from a complete 200      -> EMPTY_200 (unresolved, retryable)
        * a symbol whose own rows cannot be parsed -> ERROR for that symbol only
        * a symbol that is not a valid request symbol -> ERROR, never sent
        * a failed or unfinished request           -> the same NOT_FOUND / RATE_LIMITED /
          ERROR for every symbol sent (a request-level failure says nothing per symbol)
        * a 200 carrying bars for a symbol that was not asked for -> ERROR for
          every symbol: the vendor answered under another name and this code
          does not guess which request it belongs to

        Nothing is read from or written to the raw response cache.
        """
        asof_label = asof if asof is not None else "vendor-default"
        wanted = [str(s or "").strip().upper() for s in symbols]
        if len(set(wanted)) != len(wanted):
            raise ValueError("a symbol is listed twice in one request")

        def fail(sym: str, detail: str, status: FetchStatus = FetchStatus.ERROR, http_status=None,
                 **meta) -> AlpacaRawFetch:
            res = FetchResult(status, self.name, sym, price_basis=self.price_basis, detail=detail,
                              http_status=http_status)
            return AlpacaRawFetch(res, self.source_id, self.feed, RAW_ADJUSTMENT, asof_label, **meta)

        out: Dict[str, AlpacaRawFetch] = {}
        valid = []
        for sym in wanted:
            if _SYMBOL_RE.match(sym):
                valid.append(sym)
            else:
                out[sym] = fail(sym, f"symbol {sym!r} is not a valid request symbol; nothing was requested")
        problem = ""
        start = end = None
        if asof is not None and not _ASOF_RE.match(asof):
            problem = f"asof must be '-' or YYYY-MM-DD, got {asof!r}; nothing was requested"
        else:
            try:
                start, end = date.fromisoformat(str(start_date)[:10]), date.fromisoformat(str(end_date)[:10])
                end = min(end, self._now().astimezone(ET).date() - timedelta(days=1))
                if end < start:
                    problem = f"range {start_date}..{end_date} holds no completed session; nothing was requested"
            except ValueError as e:
                problem = f"bad date range: {e}; nothing was requested"
        if problem or not valid:
            for sym in valid:
                out[sym] = fail(sym, problem)
            return out

        # A 400 naming symbols the vendor rejects ("invalid symbol: X") says nothing about the
        # others in the list: those symbols get NOT_FOUND and the request is sent again without
        # them (bounded: each pass removes at least one symbol). Otherwise one bad ticker would
        # fail every symbol batched with it, on every retry, until all of them were parked.
        while True:
            params = self._bar_params(",".join(valid), start, end, asof)
            paged = self._request_pages(params)
            last = paged.last
            rejected = _rejected_symbols(last.status, last.error, valid) if not last.ok else []
            if not rejected:
                break
            for sym in rejected:
                out[sym] = fail(sym, f"HTTP 400: the vendor rejected the symbol ({last.error}); the other "
                                f"symbols of the request were sent again without it", FetchStatus.NOT_FOUND,
                                http_status=400, request=params, pages=0, http_requests=paged.requests,
                                pagination_complete=False)
            valid = [s for s in valid if s not in rejected]
            if not valid:
                return out
        meta = dict(request=params, pages=len(paged.pages), http_requests=paged.requests,
                    pagination_complete=paged.complete)
        if not last.ok or not paged.complete:
            code = last.status
            if not last.ok and code == 404:
                status, what = FetchStatus.NOT_FOUND, f"HTTP 404: {last.error or 'not found'}"
            elif not last.ok and code == 429:
                status = FetchStatus.RATE_LIMITED
                what = f"HTTP 429 after bounded waits: {last.error or 'too many requests'}"
            elif not last.ok:
                status = FetchStatus.ERROR
                what = f"HTTP {code}: {last.error}" if code else (last.error or "no response")
            else:
                status, code = FetchStatus.ERROR, 200
                what = f"paging did not finish within {self.max_pages} pages"
            if paged.pages:
                what += f" (after {len(paged.pages)} good page(s); partial series discarded)"
            what += f" [request for {len(valid)} symbols]"
            for sym in valid:
                out[sym] = fail(sym, what, status, http_status=code, **meta)
            return out

        frames: Dict[str, Any] = {}
        # ``_frame`` reports foreign symbols only when the requested one is empty, so look directly.
        unexpected = {str(k) for body in paged.pages if isinstance(body.get("bars"), dict)
                      for k, items in body["bars"].items() if items and str(k).upper() not in valid}
        for sym in valid:
            try:
                frames[sym], _ = self._frame(paged.pages, sym, start, end)
            except ValueError as e:
                frames[sym] = e
        if unexpected:
            for sym in valid:
                out[sym] = fail(sym, f"response carries bars for {sorted(unexpected)}, which were not requested; "
                                     "refusing to guess", http_status=200, **meta)
            return out
        fetched_at = self._now().astimezone(timezone.utc)
        for sym in valid:
            frame = frames[sym]
            if isinstance(frame, ValueError):
                out[sym] = fail(sym, f"malformed response: {frame}", http_status=200, **meta)
            elif frame.empty:
                out[sym] = fail(sym, "HTTP 200 with no bars for the symbol; Alpaca does not say why "
                                     "(unknown, delisted, no trades in range and wrong feed all look the same)",
                                FetchStatus.EMPTY_200, http_status=200, **meta)
            else:
                res = FetchResult(FetchStatus.DATA, self.name, sym, bars=frame, http_status=200,
                                  price_basis=self.price_basis, fetched_at=fetched_at,
                                  detail=f"feed={self.feed} adjustment={RAW_ADJUSTMENT} asof={asof_label}")
                out[sym] = AlpacaRawFetch(res, self.source_id, self.feed, RAW_ADJUSTMENT, asof_label, **meta)
        return out

    # ------------------------------------------------------------------
    # Request
    # ------------------------------------------------------------------

    def _bar_params(self, sym: str, start: date, end: date, asof: Optional[str]) -> Dict[str, Any]:
        params: Dict[str, Any] = {
            "symbols": sym,
            "timeframe": "1Day",
            # Explicit instants: a daily bar is stamped 04:00Z/05:00Z of its
            # trading date, so [start 00:00Z, end 23:59:59Z] covers exactly
            # the requested trading dates whatever a bare date would mean.
            "start": f"{start.isoformat()}T00:00:00Z",
            "end": f"{end.isoformat()}T23:59:59Z",
            "adjustment": RAW_ADJUSTMENT,
            "feed": self.feed,
            "limit": PAGE_LIMIT,
            "sort": "asc",
        }
        if asof is not None:
            params["asof"] = asof
        return params

    def _request_pages(self, params: Dict[str, Any]) -> PagedResult:
        """The only place this class sends a request."""
        if params.get("adjustment") != RAW_ADJUSTMENT:
            raise NonRawRequestError(
                f"the raw provider sends adjustment='raw' only; refused {params.get('adjustment')!r}")
        if params.get("feed") != self.feed:
            raise NonRawRequestError("feed of the request differs from the provider's feed")
        return self.http.get_pages(BARS_PATH, params, max_pages=self.max_pages)

    # ------------------------------------------------------------------
    # Parse
    # ------------------------------------------------------------------

    def _frame(self, pages: List[Any], sym: str, start: date, end: date):
        """Pages -> (frame, symbols present other than the requested one).

        A row that cannot be parsed fails the whole fetch: silently dropping a
        bar would shift the fingerprint window and hide a vendor fault."""
        rows: List[dict] = []
        foreign: set = set()
        for body in pages:
            bars = body.get("bars")
            if bars is None:
                continue
            if not isinstance(bars, dict):
                raise ValueError(f"'bars' is {type(bars).__name__}, expected an object keyed by symbol")
            for key, items in bars.items():
                if str(key).upper() != sym:
                    if items:
                        foreign.add(str(key))
                    continue
                for r in items or []:
                    try:
                        d = et_date(r["t"])
                        o, h, l, c, v = (float(r[k]) for k in ("o", "h", "l", "c", "v"))
                    except (KeyError, TypeError, ValueError) as e:
                        raise ValueError(f"bar {r!r}: {type(e).__name__}: {e}") from e
                    rows.append({"symbol": sym, "date": pd.Timestamp(d), "open": o, "high": h, "low": l,
                                 "close": c, "volume": v, "source": self.source_id, "feed": self.feed,
                                 "adjustment": RAW_ADJUSTMENT})
        if not rows:
            return pd.DataFrame(columns=_COLS), foreign
        df = pd.DataFrame(rows, columns=_COLS).sort_values("date").reset_index(drop=True)
        if df["date"].duplicated().any():
            dup = df.loc[df["date"].duplicated(), "date"].iloc[0].date()
            raise ValueError(f"two bars for trading date {dup}")
        df = df[(df["date"] >= pd.Timestamp(start)) & (df["date"] <= pd.Timestamp(end))].reset_index(drop=True)
        return df, set()

    # ------------------------------------------------------------------
    # Raw response cache (data/raw/ohlcv/alpaca, git-ignored)
    # ------------------------------------------------------------------

    def _cache_path(self, sym: str, start: date, end: date, asof_label: str) -> Optional[Path]:
        if self.raw_dir is None:
            return None
        asof = "nomap" if asof_label == "-" else asof_label
        return self.raw_dir / f"{sym}_{self.feed}_{start.isoformat()}_{end.isoformat()}_asof-{asof}_raw.json"

    def _write_cache(self, path: Path, fetch: AlpacaRawFetch) -> None:
        """The vendor's page bodies exactly as received, plus the request. No credentials."""
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "provider": self.name, "source_id": self.source_id, "feed": self.feed,
            "adjustment": RAW_ADJUSTMENT, "asof": fetch.asof, "path": BARS_PATH,
            "request": fetch.request, "http_status": 200,
            "fetched_at": fetch.result.fetched_at.isoformat(), "pages": fetch.responses,
        }
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload))
        tmp.replace(path)
        log.debug("alpaca %s: cached %d page(s) to %s", fetch.result.symbol, len(fetch.responses), path)

    def _load_cache(self, path: Path, sym: str, start: date, end: date,
                    params: Dict[str, Any]) -> Optional[AlpacaRawFetch]:
        """A cached complete response for exactly this request, or None.

        Only DATA responses are ever cached (an empty answer is retryable), and
        a cache file written for another feed, adjustment or request is ignored."""
        try:
            payload = json.loads(path.read_text())
            if (payload.get("adjustment") != RAW_ADJUSTMENT or payload.get("feed") != self.feed
                    or payload.get("request") != params):
                return None
            frame, foreign = self._frame(payload["pages"], sym, start, end)
            if frame.empty or foreign:
                return None
            fetched_at = datetime.fromisoformat(payload["fetched_at"])
        except (OSError, ValueError, KeyError, TypeError) as e:
            log.warning("alpaca %s: unreadable cache %s (%s); refetching", sym, path, e)
            return None
        res = FetchResult(FetchStatus.DATA, self.name, sym, bars=frame, http_status=200,
                          price_basis=self.price_basis, fetched_at=fetched_at,
                          detail=f"served from cache; feed={self.feed} adjustment={RAW_ADJUSTMENT}")
        return AlpacaRawFetch(res, self.source_id, self.feed, RAW_ADJUSTMENT, "", request=params,
                              pages=len(payload["pages"]), pagination_complete=True, from_cache=True,
                              responses=payload["pages"])
