"""Bounded, read-only access to Alpaca's market-data API for the offline pipeline.

Built on ``app.services.alpaca_rest`` (the request/auth/paging core shared with
the web client). This layer adds what an unattended offline job needs and the
web request path does not want: bounded retries with backoff that honour the
rate-limit headers, and an allow-list of endpoints.

Only GET requests to the endpoints in ``ALLOWED_PATHS`` are possible. There is
no way to reach an order, position, account or funding endpoint from here.

Documented behaviour this relies on (docs.alpaca.markets, read 2026-12-03):

* ``next_page_token`` is null on the last page; a page may hold fewer rows than
  ``limit``, so the token, not the row count, says whether there is more.
* 429 "Too many requests" carries ``X-RateLimit-Limit``, ``X-RateLimit-Remaining``
  and ``X-RateLimit-Reset`` ("the UNIX epoch when the remaining quota changes").
  The Basic plan allows 200 historical calls per minute.
* 400 invalid parameter, 401 bad credentials, 403 "the subscription does not
  cover the requested data", 500 "we recommend retrying these later".
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from app.services.alpaca_rest import ALPACA_DATA_URL, RestResponse, data_get_response, iter_pages

log = logging.getLogger(__name__)

BARS_PATH = "/v2/stocks/bars"
CORPORATE_ACTIONS_PATH = "/v1/corporate-actions"
ALLOWED_PATHS = frozenset({BARS_PATH, CORPORATE_ACTIONS_PATH})

# Asset reference data lives on the trading host. It is read-only metadata
# (symbol, name, exchange, active/inactive); only this one GET is allowed there.
ASSET_PATH_PREFIX = "/v2/assets/"
ASSET_HOSTS = frozenset({"https://paper-api.alpaca.markets", "https://api.alpaca.markets"})

RETRYABLE_HTTP = frozenset({500, 502, 503, 504})


class AlpacaCredentialsMissing(RuntimeError):
    """No Alpaca key/secret is configured. Nothing was requested."""


class EndpointNotAllowed(ValueError):
    """The offline pipeline may only GET market data and asset reference data."""


@dataclass
class PagedResult:
    pages: List[Any] = field(default_factory=list)      # bodies of the 200 pages, in order
    last: RestResponse = field(default_factory=RestResponse)
    complete: bool = False                              # last page was a 200 with no next_page_token
    requests: int = 0                                   # HTTP requests sent, retries included


class AlpacaMarketDataHttp:
    def __init__(
        self,
        api_key: str,
        secret_key: str,
        *,
        timeout: float = 15.0,
        max_retries: int = 3,
        max_wait_s: float = 65.0,
        backoff_base_s: float = 1.0,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.time,
        http_get: Optional[Callable[..., Any]] = None,
    ) -> None:
        if not api_key or not secret_key:
            raise AlpacaCredentialsMissing("Alpaca API key and secret are required")
        self.__api_key = api_key
        self.__secret_key = secret_key
        self.timeout = timeout
        self.max_retries = max(0, int(max_retries))
        self.max_wait_s = float(max_wait_s)
        self.backoff_base_s = float(backoff_base_s)
        self._sleep = sleep
        self._clock = clock
        self._http_get = http_get
        self.requests_sent = 0

    def __repr__(self) -> str:  # never show the credentials
        return f"AlpacaMarketDataHttp(timeout={self.timeout}, max_retries={self.max_retries})"

    @classmethod
    def from_app_settings(cls, **kwargs) -> "AlpacaMarketDataHttp":
        """Credentials from the app's own config loader (env / backend/.env).

        Imported here, not at module import, so importing the provider does
        not load the application settings."""
        from app.config import settings

        if not settings.ALPACA_API_KEY or not settings.ALPACA_SECRET_KEY:
            raise AlpacaCredentialsMissing(
                "ALPACA_API_KEY / ALPACA_SECRET_KEY are not set in the app configuration")
        return cls(settings.ALPACA_API_KEY, settings.ALPACA_SECRET_KEY, **kwargs)

    # ------------------------------------------------------------------ waits

    def rate_limit_wait(self, headers: Dict[str, str]) -> Optional[float]:
        """Seconds to wait before retrying a throttled call, from the response
        headers: ``Retry-After`` (seconds) if present, else ``X-RateLimit-Reset``
        (UNIX epoch). None when neither header is usable."""
        raw = headers.get("retry-after")
        if raw:
            try:
                return max(0.0, float(raw))
            except ValueError:
                pass
        raw = headers.get("x-ratelimit-reset")
        if raw:
            try:
                return max(0.0, float(raw) - self._clock())
            except ValueError:
                pass
        return None

    # -------------------------------------------------------------------- GET

    def _send(self, base_url: str, path: str, params: Dict[str, Any]) -> RestResponse:
        """One logical GET with bounded retries. Returns the last response."""
        attempt = 0
        while True:
            self.requests_sent += 1
            res = data_get_response(path, params, api_key=self.__api_key, secret_key=self.__secret_key,
                                    timeout=self.timeout, base_url=base_url, http_get=self._http_get)
            if res.status == 429:
                wait = self.rate_limit_wait(res.headers)
                if wait is None:
                    wait = self.backoff_base_s * (2 ** attempt)
                wait += 0.5  # the quota changes "at" the reset second; do not land on its edge
                if attempt >= self.max_retries or wait > self.max_wait_s:
                    return res
                log.warning("alpaca %s: HTTP 429, waiting %.1fs (attempt %d)", path, wait, attempt + 1)
            elif res.status is None or res.status in RETRYABLE_HTTP or (res.status == 200 and res.body is None):
                wait = min(self.backoff_base_s * (2 ** attempt), self.max_wait_s)
                if attempt >= self.max_retries:
                    return res
                log.warning("alpaca %s: %s, retrying in %.1fs (attempt %d)", path,
                            f"HTTP {res.status}" if res.status else res.error, wait, attempt + 1)
            else:
                return res  # 200 with a body, or a 4xx that a retry cannot change
            self._sleep(wait)
            attempt += 1

    def get(self, path: str, params: Dict[str, Any]) -> RestResponse:
        if path not in ALLOWED_PATHS:
            raise EndpointNotAllowed(f"{path!r} is not a market-data endpoint this pipeline may call")
        return self._send(ALPACA_DATA_URL, path, params)

    def get_pages(self, path: str, params: Dict[str, Any], *, max_pages: int) -> PagedResult:
        """Follow ``next_page_token`` up to ``max_pages``. ``complete`` is True
        only when the last page was a 200 without a token: a failed page or
        the page cap leaves the result incomplete, and the caller must not
        present it as the whole answer."""
        out = PagedResult()
        before = self.requests_sent

        def token_of(res: RestResponse) -> Optional[str]:
            return (res.body or {}).get("next_page_token") if res.ok and isinstance(res.body, dict) else None

        for res in iter_pages(lambda p: self.get(path, p), params, max_pages=max_pages, token_of=token_of):
            out.last = res
            if not res.ok or not isinstance(res.body, dict):
                break
            out.pages.append(res.body)
            # Out of quota with more pages to fetch: wait for the window instead of drawing a 429.
            if token_of(res) and res.headers.get("x-ratelimit-remaining") == "0":
                wait = self.rate_limit_wait(res.headers)
                if wait is not None and wait + 0.5 <= self.max_wait_s:
                    self._sleep(wait + 0.5)
        out.complete = bool(out.last.ok and isinstance(out.last.body, dict) and not token_of(out.last))
        out.requests = self.requests_sent - before
        return out

    def get_asset(self, symbol: str, *, base_url: str = "https://paper-api.alpaca.markets") -> RestResponse:
        """Read-only asset reference record (status active/inactive). 404 = unknown to Alpaca."""
        if base_url not in ASSET_HOSTS:
            raise EndpointNotAllowed(f"{base_url!r} is not an Alpaca asset host")
        sym = str(symbol).strip().upper()
        if not sym or any(c in sym for c in "/?#&% "):
            raise EndpointNotAllowed(f"refusing asset lookup for {symbol!r}")
        return self._send(base_url, ASSET_PATH_PREFIX + sym, {})
