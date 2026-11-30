import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.config import settings
from app.services.linked import crypto
from app.services.linked.catalog import get_broker
from app.services.linked.plaid_adapter import (
    PlaidError, PlaidProvider, normalize_holdings, normalize_transactions,
)

FIX = Path(__file__).parent / "fixtures"


def _load(name):
    return json.loads((FIX / name).read_text())


@pytest.fixture
def holdings():
    accounts, rows = normalize_holdings(_load("plaid_holdings.json"))
    return {a.provider_account_id: a for a in accounts}, rows


def _row(rows, name):
    return next(r for r in rows if r.display_name == name)


def test_cash_rows_fold_into_account_cash(holdings):
    accounts, rows = holdings
    assert not any(r.security_type == "cash" for r in rows)
    assert not any(r.display_name in ("U.S. Dollar", "Vanguard Federal Money Market") for r in rows)
    brk = accounts["acc_brk_1"]
    assert brk.cash_value == pytest.approx(1250.5)
    assert brk.total_value == pytest.approx(1900 + 3000 + 1000 + 250.5 + 1500 + 100 * 123.0)
    assert brk.currency == "USD"


def test_total_falls_back_to_balance_without_holdings(holdings):
    accounts, _ = holdings
    assert accounts["acc_empty_1"].total_value == 77.25
    assert accounts["acc_empty_1"].cash_value is None


def test_option_uses_option_contract(holdings):
    _, rows = holdings
    opt = _row(rows, "TSLA Dec 19 2025 300.00 Call")
    assert opt.symbol is None
    assert opt.security_type == "option"
    assert opt.option_underlying == "TSLA"
    assert opt.option_type == "call"
    assert opt.option_strike == 300.0
    assert opt.option_expiry == date(2025, 12, 19)
    assert opt.quantity == 2


def test_null_ticker_falls_back_to_name(holdings):
    _, rows = holdings
    mf = _row(rows, "Acme Growth Fund")
    assert mf.symbol is None
    assert mf.security_type == "mutual_fund"
    assert mf.market_value == pytest.approx(12300.0)  # quantity * price fallback


def test_unpriced_row_kept_with_none_value(holdings):
    _, rows = holdings
    row = _row(rows, "Mystery Note")
    assert row.market_value is None
    assert row.security_type == "other"


def test_crypto_currency_from_unofficial_code(holdings):
    _, rows = holdings
    btc = _row(rows, "Bitcoin")
    assert btc.security_type == "crypto"
    assert btc.currency == "BTC"
    assert btc.symbol == "BTC"


def test_equity_and_etf_mapping(holdings):
    _, rows = holdings
    aapl = _row(rows, "Apple Inc.")
    assert (aapl.symbol, aapl.security_type, aapl.cost_basis, aapl.price) == ("AAPL", "equity", 1500.0, 190.0)
    assert aapl.as_of is not None and aapl.as_of.date() == date(2026, 11, 27)
    assert _row(rows, "SPDR S&P 500 ETF Trust").security_type == "etf"


def test_accounts_carry_no_mask(holdings):
    accounts, _ = holdings
    for a in accounts.values():
        assert not hasattr(a, "mask")
        assert "3333" not in repr(a)


@pytest.fixture
def txns():
    return {t.provider_txn_id: t for t in normalize_transactions(_load("plaid_transactions.json"))}


def test_sell_amount_sign_normalized_positive_with_type_sell(txns):
    t = txns["txn_sell"]
    assert t.type == "sell"
    assert t.amount == 1200.0
    assert t.symbol == "SPY"
    assert t.date == date(2026, 11, 5)


def test_type_mapping(txns):
    assert txns["txn_buy"].type == "buy"
    assert txns["txn_div"].type == "dividend"
    assert txns["txn_div"].subtype == "qualified dividend"
    assert txns["txn_div"].amount == 15.4
    assert txns["txn_fee"].type == "fee"
    assert txns["txn_dep"].type == "cash"
    assert txns["txn_dep"].amount == 500.0
    assert txns["txn_cancel"].type == "other"


def test_unknown_subtype_maps_to_other(txns):
    t = txns["txn_weird"]
    assert t.type == "other"
    assert t.subtype == "brand new subtype"


class FakeClient:
    def __init__(self):
        self.link_req = None

    def link_token_create(self, req):
        self.link_req = req
        return SimpleNamespace(to_dict=lambda: {"link_token": "link-sandbox-abc"})


def test_link_token_request_shape(monkeypatch):
    monkeypatch.setattr(settings, "PLAID_WEBHOOK_URL", "https://api.example.com/hook")
    monkeypatch.setattr(settings, "PLAID_REDIRECT_URI", "https://app.example.com/oauth")
    client = FakeClient()
    out = PlaidProvider(client=client).create_link("42", broker=get_broker("fidelity"))
    assert out == {"link_token": "link-sandbox-abc"}
    d = client.link_req.to_dict()
    assert d["products"] == ["investments"]
    assert d["country_codes"] == ["US"]
    assert d["user"]["client_user_id"] == "42"
    assert d["client_name"] == "QuantTrade AI"
    assert d["language"] == "en"
    assert d["webhook"] == "https://api.example.com/hook"
    assert d["redirect_uri"] == "https://app.example.com/oauth"
    assert "access_token" not in d


def test_link_token_omits_empty_webhook_and_redirect(monkeypatch):
    monkeypatch.setattr(settings, "PLAID_WEBHOOK_URL", "")
    monkeypatch.setattr(settings, "PLAID_REDIRECT_URI", "")
    client = FakeClient()
    PlaidProvider(client=client).create_link("42", broker=get_broker("fidelity"))
    d = client.link_req.to_dict()
    assert "webhook" not in d and "redirect_uri" not in d


def test_link_token_preselects_catalog_institution():
    client = FakeClient()
    PlaidProvider(client=client).create_link("42", broker=get_broker("fidelity"))
    assert client.link_req.to_dict()["institution_id"] == "ins_12"
    client = FakeClient()
    PlaidProvider(client=client).create_link("42", broker=get_broker("vanguard"))  # no catalog id
    assert "institution_id" not in client.link_req.to_dict()


def test_link_token_retries_without_institution_when_rejected():
    class Rejects(FakeClient):
        def __init__(self):
            super().__init__()
            self.reqs = []

        def link_token_create(self, req):
            self.reqs.append(req.to_dict())
            if "institution_id" in self.reqs[-1]:
                raise PlaidError("INVALID_FIELD", "institution_id", 400)
            return super().link_token_create(req)

    client = Rejects()
    out = PlaidProvider(client=client).create_link("42", broker=get_broker("fidelity"))
    assert out == {"link_token": "link-sandbox-abc"}
    assert [("institution_id" in r) for r in client.reqs] == [True, False]


def test_link_token_update_mode(monkeypatch):
    from cryptography.fernet import Fernet
    monkeypatch.setattr(settings, "LINKED_TOKEN_KEYS", Fernet.generate_key().decode())
    conn = SimpleNamespace(credential_enc=crypto.seal("access-sandbox-secret"))
    client = FakeClient()
    PlaidProvider(client=client).create_link("42", broker=get_broker("fidelity"), update_for=conn)
    d = client.link_req.to_dict()
    assert d["access_token"] == "access-sandbox-secret"
    assert "products" not in d and "institution_id" not in d
    client = FakeClient()
    PlaidProvider(client=client).create_link("42", broker=None, update_for=conn)
    assert client.link_req.to_dict()["access_token"] == "access-sandbox-secret"


class PagedClient:
    def __init__(self, total, page):
        self.total, self.page, self.offsets = total, page, []

    def investments_transactions_get(self, req):
        offset = req.options.offset
        self.offsets.append(offset)
        n = max(0, min(self.page, self.total - offset))
        txns = [
            {"investment_transaction_id": f"t{offset + i}", "account_id": "a", "security_id": None,
             "date": date(2026, 11, 1), "name": "x", "quantity": 0, "amount": 1.0, "price": 0,
             "type": "fee", "subtype": "management fee", "iso_currency_code": "USD"}
            for i in range(n)
        ]
        resp = {"investment_transactions": txns, "securities": [], "accounts": [],
                "total_investment_transactions": self.total}
        return SimpleNamespace(to_dict=lambda: resp)


def test_fetch_transactions_paginates():
    client = PagedClient(total=7, page=3)
    out = PlaidProvider(client=client).fetch_transactions("tok", date(2026, 1, 1), date(2026, 11, 30))
    assert len(out) == 7
    assert client.offsets == [0, 3, 6]


def test_api_exception_maps_to_plaid_error_without_token():
    import plaid

    def _api_exc():
        e = plaid.ApiException(status=400, reason="Bad")
        e.body = json.dumps({"error_code": "ITEM_LOGIN_REQUIRED", "error_message": "login needed"})
        return e

    class Boom:
        def investments_holdings_get(self, req):
            raise _api_exc()

    with pytest.raises(PlaidError) as ei:
        PlaidProvider(client=Boom()).fetch_holdings("access-sandbox-secret")
    assert ei.value.code == "ITEM_LOGIN_REQUIRED"
    assert "access-sandbox-secret" not in str(ei.value)


def _api_error(status, body):
    import plaid
    e = plaid.ApiException(status=status, reason="r")
    e.body = body
    return e


@pytest.mark.parametrize("status,body,definitive", [
    (400, json.dumps({"error_code": "INVALID_PUBLIC_TOKEN", "error_message": "m"}), True),
    (429, json.dumps({"error_code": "RATE_LIMIT", "error_message": "m"}), True),
    (500, json.dumps({"error_code": "INTERNAL_SERVER_ERROR", "error_message": "m"}), False),
    (502, "<html>bad gateway</html>", False),
    (400, "<html>no code</html>", False),
    (None, json.dumps({"error_code": "INVALID_PUBLIC_TOKEN"}), False),
])
def test_wrap_definitive_rejection(status, body, definitive):
    from app.services.linked.plaid_adapter import _wrap
    err = _wrap(_api_error(status, body))
    assert err.is_definitive_rejection is definitive
    assert PlaidError("X", "y").is_definitive_rejection is False


class EndlessClient(PagedClient):
    """Claims a huge total and always returns a full page."""

    def __init__(self):
        super().__init__(total=10**9, page=2)


def test_fetch_transactions_stops_at_page_cap(caplog):
    from app.services.linked import plaid_adapter as pa
    client = EndlessClient()
    with caplog.at_level("WARNING"):
        out = PlaidProvider(client=client).fetch_transactions("tok", date(2026, 1, 1), date(2026, 11, 30))
    assert len(client.offsets) == pa._MAX_PAGES == 50
    assert len(out) == 100
    assert "linked_pagination_capped provider=plaid" in caplog.text


class ItemClient:
    def __init__(self, item):
        self.item, self.reqs = item, []

    def item_get(self, req):
        self.reqs.append(req.to_dict())
        return SimpleNamespace(to_dict=lambda: {"item": self.item, "request_id": "r"})


def test_item_institution_reads_item_get():
    client = ItemClient({"item_id": "i", "institution_id": "ins_12", "institution_name": "Fidelity"})
    assert PlaidProvider(client=client).item_institution("access-x") == ("ins_12", "Fidelity")
    assert client.reqs == [{"access_token": "access-x"}]
    client = ItemClient({"item_id": "i", "institution_id": None})
    assert PlaidProvider(client=client).item_institution("access-x") == (None, None)


def test_plaid_client_pins_sdk_loggers(monkeypatch):
    import logging
    for name in ("plaid", "plaid.rest"):
        logging.getLogger(name).setLevel(logging.DEBUG)
    PlaidProvider().client  # builds the real SDK client; no network call
    for name in ("plaid", "plaid.rest"):
        assert logging.getLogger(name).level == logging.WARNING, name
