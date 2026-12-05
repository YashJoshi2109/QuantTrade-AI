"""Alpaca asset reference records as dated observations.

Endpoint: ``GET /v2/assets/{symbol}`` on the trading host, reached only through
``AlpacaMarketDataHttp.get_asset`` (GET only, allow-listed; no order, position
or account endpoint is reachable from the offline pipeline).

What a record is used for here: the vendor's own asset id (``id``), ``status``
(``active`` / ``inactive``), ``exchange``, ``tradable``, ``name``, ``class``.
An earlier live run in this repo showed that the endpoint answers an inactive
record for a delisted symbol and 404 for a symbol the vendor never had, which
the bars endpoint cannot tell apart. The field names follow Alpaca's
documentation and that run; this module was tested offline only.

Point in time: a record says what the vendor's reference data holds **on the
day it is fetched**. It is not evidence about any earlier date, and it carries
no date of its own. ``observed_on`` is the fetch date.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from typing import Any, Callable, Dict, Optional

VENDOR = "alpaca"
SOURCE = "alpaca:assets"
FOUND, NOT_FOUND, ERROR = "found", "not_found", "error"


@dataclass(frozen=True)
class AssetObservation:
    symbol: str
    outcome: str                        # found | not_found | error
    observed_on: date
    asset_id: str = ""
    status: str = ""                    # active | inactive
    exchange: str = ""
    tradable: Optional[bool] = None
    name: str = ""
    asset_class: str = ""
    http_status: Optional[int] = None
    detail: str = ""
    vendor: str = VENDOR
    attributes: Dict[str, Any] = field(default_factory=dict)

    @property
    def found(self) -> bool:
        return self.outcome == FOUND

    @property
    def active(self) -> bool:
        return self.found and self.status == "active"


def observation_from_response(symbol: str, res: Any, observed_on: date) -> AssetObservation:
    """One ``RestResponse`` of the asset endpoint -> an observation. 404 is ``not_found``;
    a 200 without an asset id, any other status and a transport failure are ``error``."""
    sym = str(symbol).strip().upper()
    status = getattr(res, "status", None)
    body = getattr(res, "body", None)
    if status == 404:
        return AssetObservation(sym, NOT_FOUND, observed_on, http_status=404,
                                detail="the vendor has no asset record for this symbol")
    if status == 200 and isinstance(body, dict) and body.get("id"):
        tradable = body.get("tradable")
        return AssetObservation(
            sym, FOUND, observed_on, asset_id=str(body["id"]).strip().lower(), status=str(body.get("status") or "").lower(),
            exchange=str(body.get("exchange") or "").upper(), tradable=tradable if isinstance(tradable, bool) else None,
            name=str(body.get("name") or ""), asset_class=str(body.get("class") or ""), http_status=200,
            attributes={k: body[k] for k in ("symbol", "marginable", "shortable", "fractionable") if k in body})
    why = getattr(res, "error", "") or ("200 without an asset id" if status == 200 else "no usable response")
    return AssetObservation(sym, ERROR, observed_on, http_status=status, detail=str(why)[:300])


class AlpacaAssetProvider:
    name = SOURCE

    def __init__(self, http: Any, *, now_fn: Optional[Callable[[], datetime]] = None,
                 base_url: str = "https://paper-api.alpaca.markets") -> None:
        self.http = http
        self._now = now_fn or (lambda: datetime.now(timezone.utc))
        self.base_url = base_url

    def fetch(self, symbol: str) -> AssetObservation:
        """One GET. Never raises for a vendor answer; an invalid symbol raises ``EndpointNotAllowed``."""
        res = self.http.get_asset(symbol, base_url=self.base_url)
        return observation_from_response(symbol, res, self._now().date())
