"""Sync linked connections: replace holdings, upsert transactions, track status.

The decrypted credential is passed straight to the provider and never logged;
logs carry only the connection id and the provider error code.
"""
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.config import settings
from app.services.linked import crypto
from app.services.linked.models import (
    LinkedAccount, LinkedConnection, LinkedHolding, LinkedTransaction,
)
from app.services.linked.plaid_adapter import PlaidError, PlaidProvider
from app.services.linked.types import LinkedProvider

logger = logging.getLogger(__name__)

_FIRST_SYNC_DAYS = 730  # 24 months
_INCREMENTAL_DAYS = 30
# error is retried so a transient failure heals; login_required/revoked need user action
_SYNCABLE = ("active", "error", "pending_disconnect")


@dataclass(frozen=True)
class SyncResult:
    holdings: int
    transactions: int
    status: str


def get_provider(name: str) -> LinkedProvider:
    if name == "plaid":
        return PlaidProvider()
    raise ValueError(f"unknown linked provider: {name}")


def _mark(db: Session, connection_id: str, status: str, code: str | None) -> None:
    db.rollback()
    conn = db.get(LinkedConnection, connection_id)
    if conn is None:
        return
    conn.status = status
    conn.last_error_code = code
    db.commit()


def _txn_window(db: Session, conn: LinkedConnection) -> tuple:
    end = datetime.now(timezone.utc).date()
    stored = db.execute(
        select(func.count()).select_from(LinkedTransaction)
        .join(LinkedAccount, LinkedAccount.id == LinkedTransaction.account_id)
        .where(LinkedAccount.connection_id == conn.id)
    ).scalar_one()
    days = _FIRST_SYNC_DAYS if stored == 0 else _INCREMENTAL_DAYS
    return end - timedelta(days=days), end


def sync_connection(
    db: Session,
    connection_id: str,
    *,
    provider: LinkedProvider | None = None,
    include_transactions: bool | None = None,
) -> SyncResult:
    conn = db.get(LinkedConnection, connection_id)
    if conn is None:
        return SyncResult(0, 0, "gone")
    if include_transactions is None:
        include_transactions = settings.LINKED_TRANSACTIONS_ENABLED
    try:
        prov = provider or get_provider(conn.provider)
        credential = crypto.open_(conn.credential_enc)
        accounts, holdings = prov.fetch_holdings(credential)
        txns = []
        if include_transactions and (conn.provider != "plaid" or conn.history_ready):
            start, end = _txn_window(db, conn)
            try:
                txns = prov.fetch_transactions(credential, start, end)
            except PlaidError as exc:
                if exc.code != "PRODUCT_NOT_READY":
                    raise
    except PlaidError as exc:
        status = "login_required" if exc.code == "ITEM_LOGIN_REQUIRED" else "error"
        logger.warning("linked sync failed connection=%s code=%s", connection_id, exc.code)
        _mark(db, connection_id, status, exc.code)
        return SyncResult(0, 0, status)
    except Exception as exc:
        code = type(exc).__name__
        logger.warning("linked sync failed connection=%s code=%s", connection_id, code)
        _mark(db, connection_id, "error", code)
        return SyncResult(0, 0, "error")

    try:
        by_pid = {a.provider_account_id: a for a in conn.accounts}
        seen = set()
        for na in accounts:
            row = by_pid.get(na.provider_account_id)
            if row is None:
                row = LinkedAccount(connection_id=conn.id, provider_account_id=na.provider_account_id)
                db.add(row)
                by_pid[na.provider_account_id] = row
            row.name, row.type, row.subtype = na.name, na.type, na.subtype
            row.currency, row.cash_value, row.total_value = na.currency, na.cash_value, na.total_value
            seen.add(na.provider_account_id)
        for pid, row in list(by_pid.items()):
            if pid not in seen:
                db.delete(row)
                del by_pid[pid]
        db.flush()

        db.query(LinkedHolding).filter(
            LinkedHolding.account_id.in_([r.id for r in by_pid.values()])
        ).delete(synchronize_session=False)
        n_holdings = 0
        for h in holdings:
            acct = by_pid.get(h.provider_account_id)
            if acct is None:
                continue
            db.add(LinkedHolding(
                account_id=acct.id, symbol=h.symbol, display_name=h.display_name,
                security_type=h.security_type, quantity=h.quantity, price=h.price,
                market_value=h.market_value, cost_basis=h.cost_basis, currency=h.currency,
                option_underlying=h.option_underlying, option_type=h.option_type,
                option_strike=h.option_strike, option_expiry=h.option_expiry, as_of=h.as_of,
            ))
            n_holdings += 1

        n_txns = 0
        for t in txns:
            acct = by_pid.get(t.provider_account_id)
            if acct is None:
                continue
            existing = db.execute(
                select(LinkedTransaction).where(
                    LinkedTransaction.account_id == acct.id,
                    LinkedTransaction.provider_txn_id == t.provider_txn_id,
                )
            ).scalar_one_or_none()
            if existing is None:
                existing = LinkedTransaction(account_id=acct.id, provider_txn_id=t.provider_txn_id)
                db.add(existing)
            existing.date, existing.type, existing.subtype = t.date, t.type, t.subtype
            existing.symbol, existing.quantity, existing.price = t.symbol, t.quantity, t.price
            existing.amount, existing.currency = t.amount, t.currency
            n_txns += 1

        conn.status = "active"
        conn.last_error_code = None
        conn.last_synced_at = datetime.now(timezone.utc)
        db.commit()
    except Exception as exc:
        logger.warning("linked sync store failed connection=%s code=%s", connection_id, type(exc).__name__)
        _mark(db, connection_id, "error", type(exc).__name__)
        return SyncResult(0, 0, "error")
    return SyncResult(n_holdings, n_txns, "active")


def sync_all(db: Session) -> int:
    if not settings.LINKED_ENABLED:
        return 0
    ids = db.execute(
        select(LinkedConnection.id).where(LinkedConnection.status.in_(_SYNCABLE))
    ).scalars().all()
    ok = 0
    for cid in ids:
        try:
            if sync_connection(db, cid).status == "active":
                ok += 1
        except Exception as exc:
            db.rollback()
            logger.warning("linked sync_all connection=%s code=%s", cid, type(exc).__name__)
    return ok
