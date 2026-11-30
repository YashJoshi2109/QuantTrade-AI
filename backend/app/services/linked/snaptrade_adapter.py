"""SnapTrade adapter: pure normalizers plus a thin synchronous SDK client.

Shipped switched off (SNAPTRADE_ENABLED). The SDK is imported lazily, so this
module is inert unless a client is actually built. SDK calls are blocking;
callers run them via ``run_in_threadpool``. The credential string handed to
the fetch/remove methods is a JSON object ``{"user_id", "user_secret",
"authorization_id"}`` assembled just in time. Neither it, the consumer key
nor the portal URL is ever logged or placed in error text.
"""
import json
import logging
from datetime import date, datetime, timezone

from app.config import settings
from app.services.linked.types import (
    CURRENCY_LEN, NormalizedAccount, NormalizedHolding, NormalizedTransaction,
)

logger = logging.getLogger(__name__)

_PAGE_SIZE = 1000  # SnapTrade's maximum for /transactions
_MAX_PAGES = 50  # per account; a provider that never stops paging cannot hold a sync forever

_SECURITY_TYPES = {
    "stock": "equity", "adr": "equity", "preferred_stock": "equity", "cef": "equity",
    "tokenized_asset": "equity", "etf": "etf", "mutual_fund": "mutual_fund",
    "option": "option", "future_option": "option", "crypto": "crypto", "bond": "fixed_income",
    "cash": "cash",
}

_TXN_TYPES = {
    "BUY": "buy", "SELL": "sell", "DIVIDEND": "dividend", "REI": "dividend", "FEE": "fee",
    "TRANSFER": "transfer", "CONTRIBUTION": "transfer", "WITHDRAWAL": "transfer", "INTEREST": "cash",
}

_FALLBACK_CODE = "SNAPTRADE_ERROR"


class SnapTradeError(Exception):
    """Carries only a code and HTTP status, never provider text or credentials."""

    def __init__(self, code: str, message: str = "SnapTrade request failed", status: int | None = None):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.status = status


def snaptrade_user_id(user_id: int) -> str:
    return f"qt-{user_id}"


# ---- pure helpers ----------------------------------------------------------

def _num(value) -> float | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _to_date(value) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def _to_datetime(value) -> datetime | None:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _code(value) -> str | None:
    """A currency arrives either as a code string or as an object with ``code``."""
    if isinstance(value, dict):
        value = value.get("code")
    return str(value).upper()[:CURRENCY_LEN] if value else None


def _ticker(inst) -> str | None:
    if not isinstance(inst, dict):
        return None
    sym = inst.get("symbol") or inst.get("raw_symbol")
    return str(sym)[:32] if sym else None


def _kind(inst: dict) -> str:
    return str(inst.get("kind") or "").lower()


def _account_name(a: dict) -> str | None:
    return a.get("display_name") or a.get("name") or a.get("institution_name") or None


def _account_total(a: dict) -> tuple[float | None, str | None]:
    nv = a.get("net_value")
    if not isinstance(nv, dict):
        bal = a.get("balance") or {}
        nv = bal.get("total") if isinstance(bal, dict) else None
    if not isinstance(nv, dict):
        return None, None
    return _num(nv.get("amount")), _code(nv.get("currency"))


def _connection_of(a: dict) -> str | None:
    return a.get("connection_id") or a.get("brokerage_authorization")


def normalize_holdings(
    accounts: list[dict], positions: dict[str, list[dict]], *, authorization_id: str | None = None
) -> tuple[list[NormalizedAccount], list[NormalizedHolding]]:
    """accounts: SnapTrade account objects; positions: account id -> position list.

    When ``authorization_id`` is given only that connection's accounts are kept,
    because one SnapTrade user can hold several connections. Account numbers
    (masked or not) are never copied.
    """
    out_accounts: list[NormalizedAccount] = []
    holdings: list[NormalizedHolding] = []
    for a in accounts:
        if authorization_id is not None and _connection_of(a) != authorization_id:
            continue
        aid = a["id"]
        cash = 0.0
        has_cash = False
        for p in positions.get(aid) or []:
            inst = p.get("instrument") or {}
            kind = _kind(inst)
            units, price = _num(p.get("units")), _num(p.get("price"))
            value = units * price if units is not None and price is not None else None
            if kind == "cash" or p.get("cash_equivalent") is True:
                if value is not None:
                    cash += value
                    has_cash = True
                continue
            stype = _SECURITY_TYPES.get(kind, "other")
            opt = stype == "option"
            underlying = _ticker(inst.get("underlying")) if opt else None
            holdings.append(NormalizedHolding(
                provider_account_id=aid,
                security_type=stype,
                symbol=None if opt else _ticker(inst),
                display_name=inst.get("description") or (_ticker(inst) if not opt else None) or None,
                quantity=units,
                price=price,
                market_value=value,
                cost_basis=_num(p.get("cost_basis")),
                currency=_code(p.get("currency")) or _code(inst.get("currency")),
                option_underlying=underlying,
                option_type=str(inst["option_type"]).lower() if opt and inst.get("option_type") else None,
                option_strike=_num(inst.get("strike_price")) if opt else None,
                option_expiry=_to_date(inst.get("expiration_date")) if opt else None,
                as_of=_to_datetime(p.get("as_of")),
            ))
        total, currency = _account_total(a)
        out_accounts.append(NormalizedAccount(
            provider_account_id=aid,
            name=_account_name(a),
            type=a.get("kind") or a.get("account_category"),
            subtype=a.get("raw_type"),
            currency=currency,
            cash_value=cash if has_cash else None,
            total_value=total,
        ))
    return out_accounts, holdings


def normalize_transactions(account_id: str, activities: list[dict]) -> list[NormalizedTransaction]:
    out = []
    for t in activities:
        when = _to_date(t.get("trade_date")) or _to_date(t.get("settlement_date"))
        if when is None or not t.get("id"):
            continue
        raw_type = str(t.get("type") or "")
        symbol = _ticker(t.get("instrument"))
        if symbol is None and isinstance(t.get("symbol"), dict):
            sym = t["symbol"].get("symbol")
            symbol = str(sym)[:32] if isinstance(sym, str) and sym else None
        amount = _num(t.get("amount"))
        out.append(NormalizedTransaction(
            provider_account_id=account_id,
            provider_txn_id=str(t["id"]),
            date=when,
            type=_TXN_TYPES.get(raw_type.upper(), "other"),
            subtype=raw_type.lower()[:50] or None,
            symbol=symbol,
            quantity=_num(t.get("units")),
            price=_num(t.get("price")),
            amount=abs(amount) if amount is not None else None,
            currency=_code(t.get("currency")),
        ))
    return out


def _wrap(exc: Exception) -> SnapTradeError:
    status = getattr(exc, "status", None)
    body = getattr(exc, "body", None)
    if not isinstance(body, dict):  # the SDK usually parses it; a raw string is also handled
        try:
            body = json.loads(body or "{}")
        except (TypeError, ValueError):
            body = {}
    code = body.get("code") if isinstance(body, dict) else None
    status = status if isinstance(status, int) else None
    return SnapTradeError(str(code) if code else (f"HTTP_{status}" if status else _FALLBACK_CODE), status=status)


def _split(credential: str) -> tuple[str, str, str]:
    c = json.loads(credential)
    return c["user_id"], c["user_secret"], c["authorization_id"]


class SnapTradeProvider:
    name = "snaptrade"

    def __init__(self, client=None):
        self._client = client

    @property
    def client(self):
        if self._client is None:
            from snaptrade_client import SnapTrade, SnapTradeAuth

            from app.services.linked.plaid_adapter import pin_sdk_loggers

            pin_sdk_loggers("snaptrade_client")
            self._client = SnapTrade(auth=SnapTradeAuth.commercial_api_key(
                consumer_key=settings.SNAPTRADE_CONSUMER_KEY, client_id=settings.SNAPTRADE_CLIENT_ID,
            ))
        return self._client

    # Every SDK call goes through here so a wrong method name is a one-line fix.
    def _call(self, api: str, method: str, **kwargs):
        try:
            resp = getattr(getattr(self.client, api), method)(**kwargs)
            data = resp.response.data
            return json.loads(data) if data else {}
        except SnapTradeError:
            raise
        except Exception as exc:
            raise _wrap(exc) from None

    def _register(self, snaptrade_user_id: str) -> dict:
        return self._call("authentication", "register_snap_trade_user", user_id=snaptrade_user_id)

    def _login(self, user_id: str, user_secret: str, **opts) -> dict:
        return self._call("authentication", "login_snap_trade_user", user_id=user_id,
                          user_secret=user_secret, connection_type="read", **opts)

    def _delete_user(self, user_id: str) -> dict:
        return self._call("authentication", "delete_snap_trade_user", user_id=user_id)

    def _authorizations(self, user_id: str, user_secret: str) -> list[dict]:
        out = self._call("connections", "list_brokerage_authorizations", user_id=user_id, user_secret=user_secret)
        return out if isinstance(out, list) else []

    def _delete_connection(self, user_id: str, user_secret: str, authorization_id: str) -> dict:
        return self._call("connections", "delete_connection", connection_id=authorization_id,
                          user_id=user_id, user_secret=user_secret)

    def _accounts(self, user_id: str, user_secret: str) -> list[dict]:
        out = self._call("account_information", "list_all_user_accounts", user_id=user_id, user_secret=user_secret)
        results = out.get("results") if isinstance(out, dict) else out
        return results if isinstance(results, list) else []

    def _positions(self, user_id: str, user_secret: str, account_id: str) -> list[dict]:
        out = self._call("account_information", "get_all_account_positions", account_id=account_id,
                         user_id=user_id, user_secret=user_secret)
        return (out.get("results") if isinstance(out, dict) else None) or []

    def _transactions_page(self, user_id, user_secret, account_id, start, end, offset) -> dict:
        return self._call("account_information", "get_account_transactions", account_id=account_id,
                          start_date=start, end_date=end, offset=offset, limit=_PAGE_SIZE,
                          user_id=user_id, user_secret=user_secret)

    # ---- provider surface ---------------------------------------------------

    def register_user(self, snaptrade_user_id: str) -> str:
        """Register once per app user; returns the userSecret (caller seals it)."""
        secret = self._register(snaptrade_user_id).get("userSecret")
        if not secret:
            raise SnapTradeError("REGISTER_FAILED")
        return secret

    def delete_user(self, snaptrade_user_id: str) -> None:
        self._delete_user(snaptrade_user_id)

    def list_connection_ids(self, snaptrade_user_id: str, user_secret: str) -> set[str]:
        return {str(a["id"]) for a in self._authorizations(snaptrade_user_id, user_secret) if a.get("id")}

    def create_link(self, user_id, *, broker, update_for=None, user_secret: str | None = None) -> dict:
        if not user_secret or not broker.snaptrade_slug:
            raise SnapTradeError("LINK_UNAVAILABLE")
        opts = {"broker": broker.snaptrade_slug}
        if update_for is not None:
            opts["reconnect"] = update_for.provider_item_id
        resp = self._login(snaptrade_user_id(user_id), user_secret, **opts)
        url = resp.get("redirectURI")
        if not url:
            raise SnapTradeError("LINK_FAILED")
        return {"portal_url": url}

    def _scoped_accounts(self, uid: str, secret: str, auth_id: str) -> list[dict]:
        return [a for a in self._accounts(uid, secret) if _connection_of(a) == auth_id]

    def fetch_holdings(self, credential: str):
        uid, secret, auth_id = _split(credential)
        for a in self._authorizations(uid, secret):
            if str(a.get("id")) == auth_id and a.get("disabled"):
                raise SnapTradeError("CONNECTION_DISABLED")
        accounts = self._scoped_accounts(uid, secret, auth_id)
        positions = {a["id"]: self._positions(uid, secret, a["id"]) for a in accounts}
        return normalize_holdings(accounts, positions, authorization_id=auth_id)

    def fetch_transactions(self, credential: str, start: date, end: date):
        uid, secret, auth_id = _split(credential)
        out: list[NormalizedTransaction] = []
        for acct in self._scoped_accounts(uid, secret, auth_id):
            offset = 0
            for _ in range(_MAX_PAGES):
                page = self._transactions_page(uid, secret, acct["id"], start, end, offset)
                rows = page.get("data") or []
                out.extend(normalize_transactions(acct["id"], rows))
                offset += len(rows)
                total = (page.get("pagination") or {}).get("total")
                if not rows or (offset >= total if total is not None else len(rows) < _PAGE_SIZE):
                    break
            else:
                logger.warning("linked_pagination_capped provider=snaptrade pages=%s", _MAX_PAGES)
        return out

    def remove(self, credential: str) -> None:
        uid, secret, auth_id = _split(credential)
        self._delete_connection(uid, secret, auth_id)


# ---- per-user secret storage -----------------------------------------------

def get_user_secret(db, user_id: int) -> tuple[str, str] | None:
    """(snaptrade_user_id, plaintext userSecret) for an app user, or None."""
    from app.services.linked import crypto
    from app.services.linked.models import SnapTradeUser

    row = db.get(SnapTradeUser, user_id)
    if row is None:
        return None
    return row.snaptrade_user_id, crypto.open_(row.user_secret_enc)


def ensure_user(db, provider: "SnapTradeProvider", user_id: int) -> tuple[str, str]:
    """Return the app user's SnapTrade credentials, registering on first use.

    The userSecret is sealed before it is stored and committed immediately, so
    a later failure cannot lose a secret SnapTrade will not issue twice.
    """
    from sqlalchemy.exc import IntegrityError

    from app.services.linked import crypto
    from app.services.linked.models import SnapTradeUser

    existing = get_user_secret(db, user_id)
    if existing is not None:
        return existing
    st_id = snaptrade_user_id(user_id)
    secret = provider.register_user(st_id)
    try:
        db.add(SnapTradeUser(user_id=user_id, snaptrade_user_id=st_id, user_secret_enc=crypto.seal(secret)))
        db.commit()
    except IntegrityError:
        db.rollback()  # a concurrent request registered first; use its secret
        existing = get_user_secret(db, user_id)
        if existing is None:
            raise
        return existing
    return st_id, secret
