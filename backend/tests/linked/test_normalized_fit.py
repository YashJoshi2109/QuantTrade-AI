"""Normalized rows must fit the Linked* columns, and only investment accounts are kept."""
from dataclasses import fields
from datetime import date

from app.services.linked import models as m
from app.services.linked.plaid_adapter import normalize_holdings as plaid_holdings
from app.services.linked.plaid_adapter import normalize_transactions as plaid_txns
from app.services.linked.snaptrade_adapter import normalize_holdings as st_holdings
from app.services.linked.snaptrade_adapter import normalize_transactions as st_txns

LONG = "X" * 400


def _assert_fits(row, model):
    cols = model.__table__.c
    for f in fields(row):
        value = getattr(row, f.name)
        if isinstance(value, str) and f.name in cols and getattr(cols[f.name].type, "length", None):
            assert len(value) <= cols[f.name].type.length, (model.__name__, f.name, len(value))


def test_currency_columns_hold_four_letter_codes():
    for model in (m.LinkedAccount, m.LinkedHolding, m.LinkedTransaction):
        assert model.__table__.c["currency"].type.length >= 16


PLAID_DOGE = {
    "accounts": [{"account_id": "acc_c", "name": LONG, "type": "investment", "subtype": LONG,
                  "balances": {"current": 10.0, "iso_currency_code": None, "unofficial_currency_code": "DOGE"}}],
    "securities": [{"security_id": "s1", "ticker_symbol": "DOGE" + LONG, "name": LONG, "type": "cryptocurrency"}],
    "holdings": [{"account_id": "acc_c", "security_id": "s1", "quantity": 100.0, "institution_price": 0.1,
                  "institution_value": 10.0, "iso_currency_code": None, "unofficial_currency_code": "DOGE"}],
    "investment_transactions": [{"investment_transaction_id": "t1", "account_id": "acc_c", "security_id": "s1",
                                 "date": "2026-11-01", "quantity": 1, "amount": 1.0, "price": 0.1, "type": "buy",
                                 "subtype": LONG, "iso_currency_code": None, "unofficial_currency_code": "USDT"}],
}


def test_plaid_doge_fits_columns_and_keeps_code():
    accounts, holdings = plaid_holdings(PLAID_DOGE)
    txns = plaid_txns(PLAID_DOGE)
    assert accounts[0].currency == "DOGE" and holdings[0].currency == "DOGE" and txns[0].currency == "USDT"
    for a in accounts:
        _assert_fits(a, m.LinkedAccount)
    for h in holdings:
        _assert_fits(h, m.LinkedHolding)
    for t in txns:
        _assert_fits(t, m.LinkedTransaction)


def test_snaptrade_doge_fits_columns_and_keeps_code():
    accounts = [{"id": "a1", "name": LONG, "kind": LONG, "raw_type": LONG,
                 "balance": {"total": {"amount": 10, "currency": "DOGE"}}}]
    positions = {"a1": [{"units": 100, "price": 0.1, "currency": {"code": "DOGE"},
                         "instrument": {"symbol": "DOGE" + LONG, "kind": "crypto", "description": LONG}}]}
    out_accounts, holdings = st_holdings(accounts, positions)
    txns = st_txns("a1", [{"id": "t1", "trade_date": "2026-11-01", "type": "BUY" + LONG, "units": 1,
                           "amount": 1, "currency": {"code": "USDT"}, "instrument": {"symbol": LONG}}])
    assert out_accounts[0].currency == "DOGE" and holdings[0].currency == "DOGE" and txns[0].currency == "USDT"
    for a in out_accounts:
        _assert_fits(a, m.LinkedAccount)
    for h in holdings:
        _assert_fits(h, m.LinkedHolding)
    for t in txns:
        _assert_fits(t, m.LinkedTransaction)


def _acct(aid, type_, current=100.0):
    return {"account_id": aid, "name": aid, "type": type_, "subtype": None,
            "balances": {"current": current, "iso_currency_code": "USD"}}


MIXED = {
    "accounts": [_acct("inv", "investment"), _acct("brk", "brokerage"), _acct("chk", "depository", 5000.0),
                 _acct("cc", "credit", 900.0), _acct("loan", "loan", 20000.0)],
    "securities": [{"security_id": "s1", "ticker_symbol": "AAPL", "name": "Apple", "type": "equity"},
                   {"security_id": "cash", "ticker_symbol": "CUR:USD", "name": "U.S. Dollar", "type": "cash",
                    "is_cash_equivalent": True}],
    "holdings": [
        {"account_id": "inv", "security_id": "s1", "quantity": 1, "institution_price": 100.0,
         "institution_value": 100.0, "iso_currency_code": "USD"},
        {"account_id": "brk", "security_id": "s1", "quantity": 2, "institution_price": 100.0,
         "institution_value": 200.0, "iso_currency_code": "USD"},
        {"account_id": "chk", "security_id": "cash", "quantity": 5000, "institution_price": 1.0,
         "institution_value": 5000.0, "iso_currency_code": "USD"},
        {"account_id": "cc", "security_id": "s1", "quantity": 9, "institution_price": 100.0,
         "institution_value": 900.0, "iso_currency_code": "USD"},
    ],
}


def test_plaid_keeps_only_investment_accounts():
    accounts, holdings = plaid_holdings(MIXED)
    assert sorted(a.provider_account_id for a in accounts) == ["brk", "inv"]
    assert sorted(h.provider_account_id for h in holdings) == ["brk", "inv"]
    assert all(a.cash_value is None for a in accounts)

