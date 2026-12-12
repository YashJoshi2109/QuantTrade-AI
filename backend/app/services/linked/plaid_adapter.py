"""Plaid adapter: pure normalizers plus a thin synchronous SDK client.

SDK calls are blocking; callers run them via ``run_in_threadpool``. Neither
the access token nor Plaid secrets are ever logged or placed in error text.

The Plaid SDK (tens of MB) is imported lazily, only when a request is built or
sent, so importing this module (and the router) stays cheap while the feature
is off.
"""
import json
import logging
from datetime import date, datetime, timezone

from app.config import settings
from app.services.linked import crypto
from app.services.linked.types import NormalizedAccount, NormalizedHolding, NormalizedTransaction

logger = logging.getLogger(__name__)

_PAGE_SIZE = 500
_MAX_PAGES = 50  # a provider that never stops paging cannot hold a sync forever

_SECURITY_TYPES = {
    "equity": "equity",
    "etf": "etf",
    "mutual fund": "mutual_fund",
    "derivative": "option",
    "cryptocurrency": "crypto",
    "fixed income": "fixed_income",
    "cash": "cash",
}


# Plaid account types that hold securities ("brokerage" is the legacy name).
_INVESTMENT_ACCOUNT_TYPES = ("investment", "brokerage")

_FALLBACK_CODE = "PLAID_ERROR"


class PlaidError(Exception):
    def __init__(self, code: str, message: str, status: int | None = None):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.status = status

    @property
    def is_definitive_rejection(self) -> bool:
        """True only for a 4xx carrying a real Plaid error_code: Plaid refused
        the call, so no Item was created. 5xx, gateway errors and non-JSON
        bodies may arrive after Plaid acted, so they are not definitive."""
        return (
            isinstance(self.status, int)
            and 400 <= self.status < 500
            and bool(self.code)
            and self.code != _FALLBACK_CODE
        )


def _to_date(value) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _to_datetime(value) -> datetime | None:
    d = _to_date(value)
    return datetime(d.year, d.month, d.day, tzinfo=timezone.utc) if d else None


def _currency(obj: dict) -> str | None:
    return obj.get("iso_currency_code") or obj.get("unofficial_currency_code")


def _security_type(sec: dict) -> str:
    return _SECURITY_TYPES.get(sec.get("type") or "", "other")


def _is_cash(sec: dict) -> bool:
    return sec.get("type") == "cash" or sec.get("is_cash_equivalent") is True


def _option_name(opt: dict) -> str | None:
    if not opt:
        return None
    parts = [opt.get("underlying_security_ticker"), str(opt.get("expiration_date") or "") or None,
             opt.get("strike_price") and f"{opt['strike_price']:g}", opt.get("contract_type")]
    return " ".join(str(p) for p in parts if p) or None


def _effective_value(h: dict) -> float | None:
    value = h.get("institution_value")
    if value is None and h.get("quantity") is not None and h.get("institution_price") is not None:
        value = h["quantity"] * h["institution_price"]
    return value


def normalize_holdings(resp: dict) -> tuple[list[NormalizedAccount], list[NormalizedHolding]]:
    """Only investment accounts are kept: an Item can also carry checking,
    credit and loan accounts, which are not holdings and would inflate cash."""
    kept = [a for a in resp.get("accounts") or [] if a.get("type") in _INVESTMENT_ACCOUNT_TYPES]
    kept_ids = {a["account_id"] for a in kept}
    securities = {s["security_id"]: s for s in resp.get("securities") or []}
    cash: dict[str, float] = {}
    totals: dict[str, float] = {}
    holdings: list[NormalizedHolding] = []

    for h in resp.get("holdings") or []:
        acct = h["account_id"]
        if acct not in kept_ids:
            continue
        sec = securities.get(h.get("security_id")) or {}
        value = _effective_value(h)
        if value is not None:
            totals[acct] = totals.get(acct, 0.0) + value
        if _is_cash(sec):
            if value is not None:
                cash[acct] = cash.get(acct, 0.0) + value
            continue
        stype = _security_type(sec)
        opt = sec.get("option_contract") if stype == "option" else None
        opt = opt or {}
        holdings.append(NormalizedHolding(
            provider_account_id=acct,
            security_type=stype,
            symbol=None if stype == "option" else (sec.get("ticker_symbol") or None),
            display_name=sec.get("name") or (_option_name(opt) if stype == "option" else None)
            or sec.get("ticker_symbol"),
            quantity=h.get("quantity"),
            price=h.get("institution_price"),
            market_value=value,
            cost_basis=h.get("cost_basis"),
            currency=_currency(h),
            option_underlying=opt.get("underlying_security_ticker"),
            option_type=opt.get("contract_type"),
            option_strike=opt.get("strike_price"),
            option_expiry=_to_date(opt.get("expiration_date")),
            as_of=_to_datetime(h.get("institution_price_as_of")),
        ))

    accounts = []
    for a in kept:
        bal = a.get("balances") or {}
        aid = a["account_id"]
        accounts.append(NormalizedAccount(
            provider_account_id=aid,
            name=a.get("name"),
            type=a.get("type"),
            subtype=a.get("subtype"),
            currency=_currency(bal),
            cash_value=cash.get(aid),
            total_value=totals[aid] if aid in totals else bal.get("current"),
        ))
    return accounts, holdings


def _txn_type(txn_type: str | None, subtype: str | None) -> str:
    if txn_type in ("buy", "sell", "fee", "transfer"):
        return txn_type
    if txn_type == "cash":
        return "dividend" if "dividend" in (subtype or "").lower() else "cash"
    return "other"


def normalize_transactions(resp: dict) -> list[NormalizedTransaction]:
    securities = {s["security_id"]: s for s in resp.get("securities") or []}
    out = []
    for t in resp.get("investment_transactions") or []:
        sec = securities.get(t.get("security_id")) or {}
        amount = t.get("amount")
        out.append(NormalizedTransaction(
            provider_account_id=t["account_id"],
            provider_txn_id=t["investment_transaction_id"],
            date=_to_date(t["date"]),
            type=_txn_type(t.get("type"), t.get("subtype")),
            subtype=t.get("subtype"),
            symbol=sec.get("ticker_symbol") or None,
            quantity=t.get("quantity"),
            price=t.get("price"),
            amount=abs(amount) if amount is not None else None,
            currency=t.get("iso_currency_code") or t.get("unofficial_currency_code"),
        ))
    return out


def pin_sdk_loggers(*names: str) -> None:
    """Keep SDK loggers (and their .rest children) at WARNING or above, so a
    DEBUG root logger never prints request bodies carrying credentials."""
    for name in names:
        for logger_name in (name, f"{name}.rest"):
            logging.getLogger(logger_name).setLevel(logging.WARNING)


def _wrap(exc) -> PlaidError:
    """Map a plaid.ApiException to PlaidError (never carries the token)."""
    try:
        body = json.loads(exc.body or "{}")
    except (TypeError, ValueError):
        body = {}
    if not isinstance(body, dict):
        body = {}
    status = getattr(exc, "status", None)
    return PlaidError(
        body.get("error_code") or _FALLBACK_CODE,
        body.get("error_message") or "Plaid request failed",
        status if isinstance(status, int) else None,
    )


class PlaidProvider:
    name = "plaid"

    def __init__(self, client=None):
        self._client = client

    @property
    def client(self):
        if self._client is None:
            import plaid
            from plaid.api import plaid_api

            host = plaid.Environment.Production if settings.PLAID_ENV == "production" else plaid.Environment.Sandbox
            cfg = plaid.Configuration(
                host=host,
                api_key={"clientId": settings.PLAID_CLIENT_ID, "secret": settings.PLAID_SECRET},
            )
            pin_sdk_loggers("plaid")
            self._client = plaid_api.PlaidApi(plaid.ApiClient(cfg))
        return self._client

    def _call(self, method: str, request) -> dict:
        import plaid

        try:
            return getattr(self.client, method)(request).to_dict()
        except plaid.ApiException as exc:
            raise _wrap(exc) from None

    def create_link(self, user_id, *, broker, update_for=None) -> dict:
        from plaid.model.country_code import CountryCode
        from plaid.model.link_token_create_request import LinkTokenCreateRequest
        from plaid.model.link_token_create_request_user import LinkTokenCreateRequestUser
        from plaid.model.products import Products

        kwargs = {
            "client_name": "QuantTrade AI",
            "language": "en",
            "country_codes": [CountryCode("US")],
            "user": LinkTokenCreateRequestUser(client_user_id=str(user_id)),
        }
        if update_for is not None:
            kwargs["access_token"] = crypto.open_(update_for.credential_enc)
        else:
            kwargs["products"] = [Products("investments")]
        if settings.PLAID_WEBHOOK_URL:
            kwargs["webhook"] = settings.PLAID_WEBHOOK_URL
        if settings.PLAID_REDIRECT_URI:
            kwargs["redirect_uri"] = settings.PLAID_REDIRECT_URI
        # Open Link on the picked broker when the catalog knows its id (never in
        # update mode: the Item already fixes the institution). If Plaid refuses
        # the id, fall back to the normal institution search; no slot is involved.
        institution_id = broker.plaid_institution_id if (broker and update_for is None) else None
        if institution_id:
            try:
                resp = self._call("link_token_create", LinkTokenCreateRequest(**kwargs, institution_id=institution_id))
                return {"link_token": resp["link_token"]}
            except PlaidError as exc:
                if not exc.is_definitive_rejection:
                    raise
                logger.warning("plaid link preselect rejected code=%s", exc.code)
        resp = self._call("link_token_create", LinkTokenCreateRequest(**kwargs))
        return {"link_token": resp["link_token"]}

    def exchange(self, public_token: str) -> tuple[str, str]:
        from plaid.model.item_public_token_exchange_request import ItemPublicTokenExchangeRequest

        resp = self._call("item_public_token_exchange", ItemPublicTokenExchangeRequest(public_token=public_token))
        return resp["access_token"], resp["item_id"]

    def fetch_holdings(self, credential: str):
        from plaid.model.investments_holdings_get_request import InvestmentsHoldingsGetRequest

        resp = self._call("investments_holdings_get", InvestmentsHoldingsGetRequest(access_token=credential))
        return normalize_holdings(resp)

    def fetch_transactions(self, credential: str, start: date, end: date):
        from plaid.model.investments_transactions_get_request import InvestmentsTransactionsGetRequest
        from plaid.model.investments_transactions_get_request_options import (
            InvestmentsTransactionsGetRequestOptions,
        )

        out: list[NormalizedTransaction] = []
        offset = 0
        for _ in range(_MAX_PAGES):
            req = InvestmentsTransactionsGetRequest(
                access_token=credential, start_date=start, end_date=end,
                options=InvestmentsTransactionsGetRequestOptions(count=_PAGE_SIZE, offset=offset),
            )
            resp = self._call("investments_transactions_get", req)
            page = normalize_transactions(resp)
            out.extend(page)
            offset += len(page)
            if not page or offset >= (resp.get("total_investment_transactions") or 0):
                return out
        logger.warning("linked_pagination_capped provider=plaid pages=%s", _MAX_PAGES)
        return out

    def item_institution(self, access_token: str) -> tuple[str | None, str | None]:
        """(institution_id, institution_name) Plaid has for this Item (/item/get)."""
        from plaid.model.item_get_request import ItemGetRequest

        resp = self._call("item_get", ItemGetRequest(access_token=access_token))
        item = resp.get("item") or {}
        return item.get("institution_id") or None, item.get("institution_name") or None

    def remove(self, credential: str) -> None:
        from plaid.model.item_remove_request import ItemRemoveRequest

        self._call("item_remove", ItemRemoveRequest(access_token=credential))
