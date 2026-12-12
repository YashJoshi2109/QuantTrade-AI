"""A fake Alpaca market-data transport for tests. No network, invented prices.

The response SHAPES follow Alpaca's documentation (read 2026-12-03):

    GET /v2/stocks/bars        {"bars": {"SYM": [{"t","o","h","l","c","v","n","vw"}]}, "next_page_token": str|null}
    GET /v1/corporate-actions  {"corporate_actions": {"cash_dividends": [...], ...}, "next_page_token": null}
    GET /v2/assets/{symbol}    {"symbol","status": "active"|"inactive","exchange","tradable","name"} or 404

How the symbol MAPPING behaves here is an assumption, because the docs only
say that ``asof`` (default: today) is the date the symbol is interpreted on and
that ``asof="-"`` skips the mapping:

* ``asof="-"``         bars the string itself carried, whoever the company was
* ``asof=<date>``      the whole history of the company that had the symbol on that date
* a symbol nobody carries on that date -> 200 with ``"bars": {}``

``mixes_reused_ticker`` flips the default-asof behaviour for a reused ticker so
both possibilities can be tested. The live experiment decides which is real.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

TODAY = date(2026, 12, 3)
KEY, SECRET = "PKFAKEKEY000", "fake-secret-value-000"


def weekdays(start: date, end: date) -> List[date]:
    """Real trading sessions (weekends, holidays and special closures left out), like the vendor."""
    from data.security_master.trading_calendar import TradingCalendar

    return TradingCalendar().sessions(start, end)


def stamp(d: date) -> str:
    """Midnight Eastern as UTC, the way Alpaca stamps a daily bar (EDT 04:00Z, EST 05:00Z)."""
    from datetime import timezone
    from zoneinfo import ZoneInfo

    utc = datetime(d.year, d.month, d.day, tzinfo=ZoneInfo("America/New_York")).astimezone(timezone.utc)
    return utc.strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass
class Company:
    """One company: the symbols it carried over time and its raw daily bars."""
    names: List[Tuple[str, Optional[date], Optional[date]]]      # (symbol, from, to) inclusive
    first: date
    last: date
    base: float = 100.0
    splits: List[Tuple[date, float]] = field(default_factory=list)       # (ex-date, new per old)
    dividends: List[Tuple[date, float]] = field(default_factory=list)    # (ex-date, cash per share)
    feed_volume: Dict[str, float] = field(default_factory=lambda: {"sip": 1_000_000.0, "iex": 25_000.0})

    def symbol_on(self, d: date) -> Optional[str]:
        for sym, a, b in self.names:
            if (a is None or a <= d) and (b is None or d <= b):
                return sym
        return None

    def raw_close(self, d: date) -> float:
        px = self.base + (d - self.first).days * 0.01
        for ex, ratio in self.splits:
            if d >= ex:
                px /= ratio
        return round(px, 4)

    def adjust_factor(self, d: date) -> float:
        f = 1.0
        for ex, ratio in self.splits:
            if d < ex:
                f /= ratio
        for ex, cash in self.dividends:
            if d < ex:
                f *= 1 - cash / self.raw_close(ex - timedelta(days=1))
        return f

    def bars(self, feed: str, adjustment: str) -> List[Tuple[date, dict]]:
        out = []
        for d in weekdays(self.first, self.last):
            c = self.raw_close(d)
            f = self.adjust_factor(d) if adjustment == "all" else 1.0
            spread = 0.5 if feed == "sip" else 0.3     # one exchange sees a narrower range
            v = self.feed_volume.get(feed, 0.0)
            if not v:
                continue
            out.append((d, {"t": stamp(d), "o": round((c - 0.1) * f, 4), "h": round((c + spread) * f, 4),
                            "l": round((c - spread) * f, 4), "c": round(c * f, 4),
                            "v": v / (f if adjustment == "all" and self.splits else 1.0), "n": 10, "vw": c * f}))
        return out


class FakeResponse:
    def __init__(self, status: int, body: Any = None, headers: Optional[dict] = None, text: str = ""):
        self.status_code = status
        self._body = body
        self.headers = headers or {"X-RateLimit-Limit": "200", "X-RateLimit-Remaining": "150",
                                   "X-RateLimit-Reset": "1796300000"}
        self.text = text or ""

    def json(self):
        if self._body is None:
            raise ValueError("no JSON body")
        return self._body


class FakeAlpaca:
    def __init__(self, companies: Optional[List[Company]] = None, *, page_size: int = 10000,
                 mixes_reused_ticker: bool = False) -> None:
        self.companies = companies or []
        self.page_size = page_size
        self.mixes_reused_ticker = mixes_reused_ticker
        self.assets: Dict[str, dict] = {}
        self.actions: Dict[str, List[dict]] = {}      # group -> records
        self.calls: List[dict] = []                   # {"url", "path", "params"} (headers checked, not kept)
        self.queue: List[FakeResponse] = []           # forced responses, used first
        self.bad_auth = 0
        self.empty_symbols: set = set()               # symbols the vendor has nothing for yet (200, no bars)

    # -------------------------------------------------------------- transport

    def get(self, url: str, params: Optional[dict] = None, timeout: Optional[float] = None,
            headers: Optional[dict] = None) -> FakeResponse:
        params = dict(params or {})
        path = "/" + url.split("/", 3)[3]
        self.calls.append({"url": url, "path": path, "params": params, "timeout": timeout})
        if (headers or {}).get("APCA-API-KEY-ID") != KEY or (headers or {}).get("APCA-API-SECRET-KEY") != SECRET:
            self.bad_auth += 1
            return FakeResponse(401, {"message": "unauthorized."})
        if self.queue:
            item = self.queue.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        if path == "/v2/stocks/bars":
            return self._bars(params)
        if path == "/v1/corporate-actions":
            return FakeResponse(200, {"corporate_actions": self._actions(params), "next_page_token": None})
        if path.startswith("/v2/assets/"):
            rec = self.assets.get(path.rsplit("/", 1)[1])
            return FakeResponse(200, rec) if rec else FakeResponse(404, {"code": 40410000, "message": "asset not found"})
        return FakeResponse(404, {"message": "endpoint not found."})

    # -------------------------------------------------------------- bars

    def _series(self, symbol: str, asof: Optional[str], feed: str, adjustment: str) -> List[Tuple[date, dict]]:
        if asof == "-":
            out = []
            for c in self.companies:
                out += [(d, b) for d, b in c.bars(feed, adjustment) if c.symbol_on(d) == symbol]
            return sorted(out, key=lambda x: x[0])
        on = TODAY if asof is None else date.fromisoformat(asof)
        owners = [c for c in self.companies if c.symbol_on(on) == symbol]
        if asof is None and self.mixes_reused_ticker:
            owners = [c for c in self.companies if any(n[0] == symbol for n in c.names)]
        out = []
        for c in owners:
            out += c.bars(feed, adjustment)
        return sorted(out, key=lambda x: x[0])

    def _bars(self, params: dict) -> FakeResponse:
        if params.get("adjustment") not in ("raw", "split", "dividend", "all"):
            return FakeResponse(400, {"message": "invalid adjustment"})
        symbol = params["symbols"]
        start = datetime.fromisoformat(params["start"].replace("Z", "+00:00")).date()
        end = datetime.fromisoformat(params["end"].replace("Z", "+00:00")).date()
        if "," in symbol:
            return self._bars_many(params, symbol.split(","), start, end)
        if symbol in self.empty_symbols:
            return FakeResponse(200, {"bars": {}, "next_page_token": None})
        rows = [b for d, b in self._series(symbol, params.get("asof"), params.get("feed", "sip"),
                                           params["adjustment"]) if start <= d <= end]
        offset = int(params.get("page_token") or 0)
        size = min(int(params.get("limit", 1000)), self.page_size)
        page = rows[offset:offset + size]
        token = str(offset + size) if offset + size < len(rows) else None
        return FakeResponse(200, {"bars": {symbol: page} if page else {}, "next_page_token": token})

    def _bars_many(self, params: dict, symbols: List[str], start: date, end: date) -> FakeResponse:
        """Several symbols in one request. Assumption (Alpaca documents the
        parameter, not the order): bars are grouped by symbol in sorted order,
        ``limit`` counts bars across all symbols, and ``next_page_token``
        continues the same list."""
        rows: List[Tuple[str, dict]] = []
        for sym in sorted(symbols):
            if sym in self.empty_symbols:
                continue
            rows += [(sym, b) for d, b in self._series(sym, params.get("asof"), params.get("feed", "sip"),
                                                       params["adjustment"]) if start <= d <= end]
        offset = int(params.get("page_token") or 0)
        size = min(int(params.get("limit", 1000)), self.page_size)
        page: Dict[str, list] = {}
        for sym, b in rows[offset:offset + size]:
            page.setdefault(sym, []).append(b)
        token = str(offset + size) if offset + size < len(rows) else None
        return FakeResponse(200, {"bars": page, "next_page_token": token})

    def _actions(self, params: dict) -> dict:
        syms = set(str(params.get("symbols", "")).split(","))
        start, end = params.get("start", "0000"), params.get("end", "9999")
        out: Dict[str, list] = {}
        for group, records in self.actions.items():
            keep = [r for r in records
                    if (r.get("symbol") or r.get("old_symbol") or r.get("acquiree_symbol")) in syms
                    and start <= str(r.get("ex_date") or r.get("process_date") or r.get("effective_date")) <= end]
            if keep:
                out[group] = keep
        return out


def make_http(fake: FakeAlpaca, **kw):
    """The pipeline's HTTP layer wired to the fake, with instant sleeps recorded in ``sleeps``."""
    from data.providers.alpaca_http import AlpacaMarketDataHttp

    sleeps: List[float] = []
    http = AlpacaMarketDataHttp(KEY, SECRET, http_get=fake.get, sleep=sleeps.append,
                                clock=kw.pop("clock", lambda: 1796300000.0 - 30), **kw)
    http.sleeps = sleeps
    return http


def now_fn():
    from datetime import timezone

    return datetime(TODAY.year, TODAY.month, TODAY.day, 15, 0, tzinfo=timezone.utc)
