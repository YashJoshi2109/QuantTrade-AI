"""Alpaca market-data REST core: auth headers, one GET, next_page_token paging.

Shared by the web client (``app.services.alpaca_client``) and the offline data
pipeline (``data.providers.ohlcv.alpaca``). It is deliberately small:

* it imports nothing from the application (no settings, no database, no Redis,
  no scheduler), so offline code can import it without starting any of them;
* credentials are arguments, never read from here;
* it issues GET requests only. There is no order, account or funding call in
  this module and none may be added.

``data_get_response`` keeps what the web client's ``_data_get`` throws away:
the HTTP status, the response headers (rate-limit quota) and the error text.
The offline pipeline needs them to tell an empty answer from a throttle or a
failure; the web client keeps its old "body or None" contract on top of it.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterator, Optional

ALPACA_DATA_URL = "https://data.alpaca.markets"
DEFAULT_TIMEOUT_S = 8.0


def auth_headers(api_key: str, secret_key: str) -> Dict[str, str]:
    return {"APCA-API-KEY-ID": api_key, "APCA-API-SECRET-KEY": secret_key}


@dataclass
class RestResponse:
    """Outcome of one GET. ``status`` is None when no HTTP response was received."""
    status: Optional[int] = None
    body: Optional[Any] = None           # parsed JSON; None if absent or not JSON
    headers: Dict[str, str] = field(default_factory=dict)   # lower-cased names
    error: str = ""                      # transport / parse failure, or the vendor's message

    @property
    def ok(self) -> bool:
        return self.status == 200 and self.body is not None


def _vendor_message(body: Any, text: str) -> str:
    if isinstance(body, dict) and body.get("message"):
        return str(body["message"])[:300]
    return (text or "").strip()[:300]


def data_get_response(
    path: str,
    params: Dict[str, Any],
    *,
    api_key: str,
    secret_key: str,
    timeout: float = DEFAULT_TIMEOUT_S,
    base_url: str = ALPACA_DATA_URL,
    http_get: Optional[Callable[..., Any]] = None,
) -> RestResponse:
    """One authenticated GET. Never raises; never logs or returns the credentials."""
    try:
        if http_get is None:
            import httpx

            http_get = httpx.get
        r = http_get(base_url + path, params=params, timeout=timeout,
                     headers=auth_headers(api_key, secret_key))
    except Exception as e:  # noqa: BLE001  (transport failure is an outcome, not a crash)
        return RestResponse(error=f"{type(e).__name__}: {e}")
    status = getattr(r, "status_code", None)
    headers = {str(k).lower(): str(v) for k, v in dict(getattr(r, "headers", {}) or {}).items()}
    try:
        body = r.json()
    except Exception as e:  # noqa: BLE001
        text = str(getattr(r, "text", "") or "")
        if status == 200:
            return RestResponse(status=status, headers=headers, error=f"invalid JSON: {type(e).__name__}: {e}")
        return RestResponse(status=status, headers=headers, error=_vendor_message(None, text))
    if status != 200:
        return RestResponse(status=status, body=body, headers=headers,
                            error=_vendor_message(body, str(getattr(r, "text", "") or "")))
    return RestResponse(status=status, body=body, headers=headers)


def iter_pages(
    fetch: Callable[[Dict[str, Any]], Any],
    params: Dict[str, Any],
    *,
    max_pages: int,
    token_of: Callable[[Any], Optional[str]],
) -> Iterator[Any]:
    """Follow ``next_page_token``: yield each page ``fetch`` returns.

    ``fetch`` gets the request parameters, with ``page_token`` added from the
    second page on. Paging stops when a page carries no token (``token_of``
    returns a falsy value, which is also how a failed page ends it) or after
    ``max_pages`` pages. A caller that must know whether the last page still
    had a token checks ``token_of`` on the last page it received.
    """
    token: Optional[str] = None
    for _ in range(max_pages):
        page_params = dict(params)
        if token:
            page_params["page_token"] = token
        page = fetch(page_params)
        yield page
        token = token_of(page)
        if not token:
            return
