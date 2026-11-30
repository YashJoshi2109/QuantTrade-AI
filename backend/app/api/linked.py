"""Linked investment accounts API (read-only), provider neutral.

Credentials never leave this layer: responses are built from explicit schemas
and nothing here logs a token, a public token or a webhook header/body.
"""
import asyncio
import hashlib
import inspect
import json
import logging
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Callable, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from app.api.auth import require_auth
from app.middleware.rate_limit import client_ip
from app.config import settings
from app.db.database import get_db
from app.services.linked import crypto
from app.services.linked.catalog import (
    BROKERS, OTHER_SLUG, broker_for_institution, catalog_institution_id, get_broker, route_broker,
)
from app.services.linked.delete import remove_connection
from app.services.linked.models import (
    LinkConsent, LinkedAccount, LinkedConnection, LinkedHolding, LinkedTransaction,
)
from app.services.linked.plaid_adapter import PlaidError, PlaidProvider
from app.services.linked.readiness import linked_ready
from app.services.linked.plaid_webhook import (
    WebhookAuthError, default_key_lookup, handle_plaid_event, verify_plaid_webhook,
)
from app.services.linked.snaptrade_adapter import SnapTradeProvider, ensure_user, get_user_secret
from app.services.linked.snaptrade_webhook import handle_snaptrade_event, verify_snaptrade_webhook
from app.services.linked.slots import SlotsFullError, refund_slot, reserve_slot, slots_left
from app.services.linked.sync import sync_connection

logger = logging.getLogger(__name__)

SYNC_COOLDOWN_SECONDS = 600
PENDING_TTL = timedelta(minutes=10)
INSTITUTION_UNIQUE = "uq_linked_conn_user_provider_inst"
WEBHOOK_LIMIT_PER_MINUTE = 60


def _require_enabled() -> None:
    # Plain-string detail: the frontend's isLinkedDisabled matches on it.
    if not linked_ready():
        raise HTTPException(status_code=404, detail="Not found")


def _require_snaptrade() -> None:
    if not settings.SNAPTRADE_ENABLED:
        raise HTTPException(status_code=404, detail="Not found")


router = APIRouter(prefix="/linked", tags=["linked"], dependencies=[Depends(_require_enabled)])


# ---- helpers ---------------------------------------------------------------

def _err(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message})


def get_plaid_provider() -> PlaidProvider:
    return PlaidProvider()


def get_snaptrade_provider() -> SnapTradeProvider:
    return SnapTradeProvider()


def get_webhook_key_lookup() -> Callable[[str], dict]:
    return default_key_lookup()


def _session_factory() -> Session:
    from app.db import database
    return database.SessionLocal()


def _client_ip(request: Request) -> str:
    # Trusted-proxy aware: behind nginx request.client is the proxy for everyone.
    return client_ip(request)[0]


# Process-local fallback when Redis is unavailable: key -> (expires_at, count).
_local_hits: dict[str, tuple[float, int]] = {}


def _local_count(key: str, window: int) -> int:
    now = time.monotonic()
    if len(_local_hits) > 10_000:
        for k in [k for k, (exp, _) in _local_hits.items() if exp <= now]:
            _local_hits.pop(k, None)
    exp, count = _local_hits.get(key, (0.0, 0))
    if exp <= now:
        exp, count = now + window, 0
    count += 1
    _local_hits[key] = (exp, count)
    return count


async def _redis_call(result):
    return await result if inspect.isawaitable(result) else result


async def _set_once(request: Request, key: str, ttl: int) -> bool:
    """True when this call took the key (SET NX EX); False when it was already held."""
    redis = getattr(request.app.state, "redis", None)
    if redis is not None:
        try:
            return bool(await _redis_call(redis.set(key, 1, nx=True, ex=ttl)))
        except Exception as exc:
            logger.warning("linked rate-limit redis error code=%s", type(exc).__name__)
    return _local_count(key, ttl) == 1


async def _clear_key(request: Request, key: str) -> None:
    """Release a key taken by _set_once (Redis and the process-local fallback)."""
    redis = getattr(request.app.state, "redis", None)
    if redis is not None:
        try:
            await _redis_call(redis.delete(key))
        except Exception as exc:
            logger.warning("linked rate-limit redis error code=%s", type(exc).__name__)
    _local_hits.pop(key, None)


def _sync_key(connection_id: str) -> str:
    return f"linked:sync:{connection_id}"


async def _within_limit(request: Request, key: str, limit: int, window: int) -> bool:
    redis = getattr(request.app.state, "redis", None)
    if redis is not None:
        try:
            n = await _redis_call(redis.incr(key))
            if n == 1:
                await _redis_call(redis.expire(key, window))
            return n <= limit
        except Exception as exc:
            logger.warning("linked rate-limit redis error code=%s", type(exc).__name__)
    return _local_count(key, window) <= limit


def _provider_for(conn: LinkedConnection, plaid, snaptrade):
    """Pick the adapter for a stored connection; SnapTrade rows are 404 while it is off."""
    if conn.provider == "snaptrade":
        if not settings.SNAPTRADE_ENABLED:
            raise _err(404, "not_found", "Connection not found.")
        return snaptrade
    return plaid


def _own_connection(db: Session, connection_id: str, user_id: int) -> LinkedConnection:
    conn = db.get(LinkedConnection, connection_id)
    if conn is None or conn.user_id != user_id or conn.status == "pending":
        raise _err(404, "not_found", "Connection not found.")
    return conn


def _has_consent(db: Session, user_id: int, provider: str) -> bool:
    return db.execute(
        select(LinkConsent.id).where(LinkConsent.user_id == user_id, LinkConsent.provider == provider).limit(1)
    ).first() is not None


def _all_slots_left(db: Session) -> dict[str, int]:
    return {"plaid": slots_left(db, "plaid"), "snaptrade": slots_left(db, "snaptrade")}


# ---- schemas ---------------------------------------------------------------

class BrokerOut(BaseModel):
    slug: str
    name: str
    provider: Literal["plaid", "snaptrade"] | None
    status: Literal["available", "linked", "waitlist"]


class ConsentIn(BaseModel):
    provider: Literal["plaid", "snaptrade"]
    copy_version: str = Field(min_length=1, max_length=50)


class LinkIn(BaseModel):
    # Required for a new link; ignored in update mode (connection_id set),
    # where the stored connection decides the provider and institution.
    broker_slug: str | None = Field(default=None, max_length=100)
    connection_id: str | None = None


class LinkOut(BaseModel):
    provider: Literal["plaid", "snaptrade"]
    link_token: str | None = None
    portal_url: str | None = None


class ExchangeIn(BaseModel):
    public_token: str = Field(min_length=1, max_length=500)
    institution_id: str = Field(min_length=1, max_length=255)
    institution_name: str | None = Field(default=None, max_length=255)
    broker_slug: str = Field(min_length=1, max_length=100)


class ExchangeOut(BaseModel):
    connection_id: str


class SnapTradeCompleteIn(BaseModel):
    authorization_id: str = Field(min_length=1, max_length=255)
    broker_slug: str = Field(min_length=1, max_length=100)


class ConnectionOut(BaseModel):
    id: str
    provider: str
    broker_slug: str | None
    institution_name: str | None
    status: str
    last_synced_at: datetime | None
    history_ready: bool


class SyncOut(BaseModel):
    holdings: int
    transactions: int
    status: str


class AccountOut(BaseModel):
    id: str
    connection_id: str
    name: str | None
    type: str | None
    subtype: str | None
    currency: str | None
    cash_value: float | None
    total_value: float | None


class HoldingOut(BaseModel):
    account_id: str
    institution_name: str | None  # display name only, tells two connections apart
    symbol: str | None
    display_name: str | None
    security_type: str
    quantity: float | None
    price: float | None
    market_value: float | None
    cost_basis: float | None
    currency: str | None
    option_underlying: str | None
    option_type: str | None
    option_strike: float | None
    option_expiry: date | None
    as_of: datetime | None


class TotalsOut(BaseModel):
    market_value: float
    cash_value: float
    by_type: dict[str, float]


class HoldingsOut(BaseModel):
    accounts: list[AccountOut]
    holdings: list[HoldingOut]
    totals: TotalsOut


class TransactionOut(BaseModel):
    id: str
    account_id: str
    date: date
    type: str
    subtype: str | None
    symbol: str | None
    quantity: float | None
    price: float | None
    amount: float | None
    currency: str | None


# ---- routes ----------------------------------------------------------------

def _linked_broker(provider: str, institution_id: str | None, broker_slug: str | None):
    """The catalog broker a stored connection really is, or None.

    The institution id decides. A stored slug counts only for a broker the
    catalog has no id for (so a legacy row whose picked broker differs from the
    institution actually linked does not mark that broker), and "other" never does.
    """
    broker = broker_for_institution(provider, institution_id)
    if broker is None and broker_slug != OTHER_SLUG:
        candidate = get_broker(broker_slug)
        if candidate is not None and catalog_institution_id(candidate, provider) is None:
            broker = candidate
    return broker


@router.get("/brokers", response_model=list[BrokerOut])
def list_brokers(user=Depends(require_auth), db: Session = Depends(get_db)):
    left = _all_slots_left(db)
    linked: dict[str, str] = {}
    for prov, inst, slug in db.execute(
        select(LinkedConnection.provider, LinkedConnection.institution_id, LinkedConnection.broker_slug)
        .where(LinkedConnection.user_id == user.id, LinkedConnection.status != "pending")
    ).all():
        broker = _linked_broker(prov, inst, slug)
        if broker is not None:
            linked.setdefault(broker.slug, prov)
    out = []
    for b in BROKERS:
        routed = route_broker(b.slug, snaptrade_enabled=settings.SNAPTRADE_ENABLED, slots_left=left)
        if b.slug in linked:
            out.append(BrokerOut(slug=b.slug, name=b.name, provider=linked[b.slug], status="linked"))
        elif routed is None:
            out.append(BrokerOut(slug=b.slug, name=b.name, provider=None, status="waitlist"))
        else:
            out.append(BrokerOut(slug=b.slug, name=b.name, provider=routed, status="available"))
    return out


@router.post("/consent", status_code=204)
def record_consent(body: ConsentIn, request: Request, user=Depends(require_auth), db: Session = Depends(get_db)):
    ip_hash = hashlib.sha256((_client_ip(request) + settings.SECRET_KEY).encode()).hexdigest()
    db.add(LinkConsent(user_id=user.id, provider=body.provider, copy_version=body.copy_version, ip_hash=ip_hash))
    db.commit()
    return Response(status_code=204)


@router.post("/link", response_model=LinkOut)
async def create_link(
    body: LinkIn,
    request: Request,
    user=Depends(require_auth),
    db: Session = Depends(get_db),
    plaid: PlaidProvider = Depends(get_plaid_provider),
    snaptrade: SnapTradeProvider = Depends(get_snaptrade_provider),
):
    out = await run_in_threadpool(_issue_link, body, user.id, db, plaid, snaptrade)
    if body.connection_id is not None:
        # The user is repairing this connection: the sync that follows must not
        # be blocked by a cooldown taken while it was broken.
        await _clear_key(request, _sync_key(body.connection_id))
    return out


def _issue_link(body: LinkIn, user_id: int, db: Session, plaid, snaptrade) -> LinkOut:
    update_for = None
    if body.connection_id is not None:
        # Update mode needs only the connection; its stored slug may be "other"
        # or not match the institution, so the broker comes from the row.
        update_for = _own_connection(db, body.connection_id, user_id)
        provider = update_for.provider
        broker = (broker_for_institution(provider, update_for.institution_id)
                  or get_broker(update_for.broker_slug))
    else:
        broker = get_broker(body.broker_slug)
        if broker is None:
            raise _err(404, "unknown_broker", "That brokerage is not supported.")
        provider = route_broker(
            broker.slug, snaptrade_enabled=settings.SNAPTRADE_ENABLED, slots_left=_all_slots_left(db)
        )
        if provider is None:
            raise _err(409, "slots_full", "Connections for this brokerage are full right now.")

    if provider == "snaptrade" and (not settings.SNAPTRADE_ENABLED or broker is None or broker.snaptrade_slug is None):
        raise _err(409, "provider_unavailable", "This brokerage cannot be linked yet.")
    if provider not in ("plaid", "snaptrade"):
        raise _err(409, "provider_unavailable", "This brokerage cannot be linked yet.")
    if not _has_consent(db, user_id, provider):
        raise _err(428, "consent_required", "Please accept the connection terms first.")

    if update_for is None:
        if provider == "snaptrade":
            same_broker = LinkedConnection.institution_id == broker.snaptrade_slug
        elif broker.plaid_institution_id:
            same_broker = LinkedConnection.institution_id == broker.plaid_institution_id
        else:
            same_broker = LinkedConnection.broker_slug == broker.slug
        dup = db.execute(
            select(LinkedConnection.id).where(
                LinkedConnection.user_id == user_id, LinkedConnection.provider == provider, same_broker,
            ).limit(1)
        ).first()
        if dup is not None:
            raise _err(409, "already_linked", "You already linked this brokerage.")

    try:
        if provider == "snaptrade":
            _, secret = ensure_user(db, snaptrade, user_id)
            result = snaptrade.create_link(user_id, broker=broker, update_for=update_for, user_secret=secret)
        else:
            result = plaid.create_link(user_id, broker=broker, update_for=update_for)
    except Exception as exc:
        db.rollback()
        logger.warning("linked create_link error code=%s", getattr(exc, "code", None) or type(exc).__name__)
        raise _err(502, "provider_error", "The provider could not start the link. Try again later.")
    return LinkOut(provider=provider, link_token=result.get("link_token"), portal_url=result.get("portal_url"))


def _is_stale(created_at: datetime | None) -> bool:
    if created_at is None:
        return False
    if created_at.tzinfo is None:
        created_at = created_at.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - created_at > PENDING_TTL


def _is_institution_unique(exc: Exception) -> bool:
    if not isinstance(exc, IntegrityError):
        return False
    orig = getattr(exc, "orig", None)
    name = getattr(getattr(orig, "diag", None), "constraint_name", None)
    if name:
        return name == INSTITUTION_UNIQUE
    detail = str(orig or exc)
    return INSTITUTION_UNIQUE in detail or "linked_connections.institution_id" in detail


def _background_sync(connection_id: str, provider) -> None:
    db = _session_factory()
    try:
        sync_connection(db, connection_id, provider=provider)
    except Exception as exc:
        logger.warning("linked initial sync failed connection=%s code=%s", connection_id, type(exc).__name__)
    finally:
        db.close()


@router.post("/plaid/exchange", response_model=ExchangeOut)
def plaid_exchange(
    body: ExchangeIn,
    background: BackgroundTasks,
    user=Depends(require_auth),
    db: Session = Depends(get_db),
    plaid: PlaidProvider = Depends(get_plaid_provider),
):
    if get_broker(body.broker_slug) is None:
        raise _err(404, "unknown_broker", "That brokerage is not supported.")
    if not _has_consent(db, user.id, "plaid"):
        raise _err(428, "consent_required", "Please accept the connection terms first.")

    # (a) pre-check: an in-flight marker younger than the TTL, or a finished
    # connection, means this institution is taken. A stale marker is abandoned.
    existing = db.execute(
        select(LinkedConnection).where(
            LinkedConnection.user_id == user.id,
            LinkedConnection.provider == "plaid",
            LinkedConnection.institution_id == body.institution_id,
        )
    ).scalars().first()
    if existing is not None:
        if existing.status == "pending" and _is_stale(existing.created_at):
            db.delete(existing)
            db.commit()
        elif existing.status == "pending":
            raise _err(409, "already_linked", "A connection to this broker is already in progress.")
        else:
            raise _err(409, "already_linked", "You already linked this brokerage.")

    # (b) Plaid counts an Item at exchange and never frees it, so the committed
    # slot count must never be lower than the Items that exist. Reserve the slot
    # and insert an in-flight placeholder (guarded by the per-institution unique
    # key) in one transaction, so a concurrent double-submit cannot also exchange.
    try:
        reserve_slot(db, "plaid")
    except SlotsFullError:
        db.rollback()
        raise _err(409, "slots_full", "Connections for this brokerage are full right now.")
    except IntegrityError:
        db.rollback()
        raise _err(409, "slots_full_retry", "Please try again.")
    # The institution the user actually linked decides the stored broker; the
    # pick in our list is only where Link opened.
    linked_broker = broker_for_institution("plaid", body.institution_id)
    placeholder_id = str(uuid.uuid4())
    try:
        db.add(LinkedConnection(
            id=placeholder_id,
            user_id=user.id,
            provider="plaid",
            provider_item_id=f"pending:{uuid.uuid4().hex}",
            credential_enc="",
            institution_id=body.institution_id,
            institution_name=body.institution_name,
            broker_slug=linked_broker.slug if linked_broker else OTHER_SLUG,
            status="pending",
        ))
        db.flush()
        db.commit()
    except IntegrityError:
        db.rollback()  # also undoes the slot reservation
        raise _err(409, "already_linked", "A connection to this broker is already in progress.")

    def _drop_placeholder(refund: bool) -> None:
        try:
            db.query(LinkedConnection).filter(
                LinkedConnection.id == placeholder_id, LinkedConnection.status == "pending"
            ).delete(synchronize_session=False)
            if refund:
                refund_slot(db, "plaid")
            db.commit()
        except Exception as cleanup_exc:
            db.rollback()
            logger.error("linked placeholder cleanup failed code=%s", type(cleanup_exc).__name__)

    # (c) exchange. Refund only on a definitive Plaid rejection (4xx with a real
    # error_code); any other failure may have created an Item, so the slot stays.
    try:
        access_token, item_id = plaid.exchange(body.public_token)
    except Exception as exc:
        definitive = isinstance(exc, PlaidError) and exc.is_definitive_rejection
        logger.warning(
            "linked exchange failed code=%s refunded=%s",
            getattr(exc, "code", None) or type(exc).__name__, int(definitive),
        )
        _drop_placeholder(refund=definitive)
        raise _err(502, "provider_error", "The provider could not complete the link. Try again later.")

    # (d) activate the placeholder. The slot is already committed; on failure
    # only the placeholder is undone.
    try:
        conn = db.get(LinkedConnection, placeholder_id)
        conn.credential_enc = crypto.seal(access_token)
        conn.provider_item_id = item_id
        conn.status = "active"
        db.commit()
        connection_id = placeholder_id
    except Exception as exc:
        db.rollback()
        try:
            plaid.remove(access_token)
        except Exception as rm_exc:
            logger.error("linked_orphan_item_not_removed code=%s", type(rm_exc).__name__)
        _drop_placeholder(refund=False)
        logger.error("linked_slot_spent_unbacked code=%s", type(exc).__name__)
        if _is_institution_unique(exc):
            raise _err(409, "already_linked", "You already linked this brokerage.")
        raise _err(500, "persist_failed", "The link could not be saved. Please contact support.")

    background.add_task(_background_sync, connection_id, plaid)
    return ExchangeOut(connection_id=connection_id)


@router.post("/snaptrade/complete", response_model=ExchangeOut, dependencies=[Depends(_require_snaptrade)])
def snaptrade_complete(
    body: SnapTradeCompleteIn,
    background: BackgroundTasks,
    user=Depends(require_auth),
    db: Session = Depends(get_db),
    snaptrade: SnapTradeProvider = Depends(get_snaptrade_provider),
):
    broker = get_broker(body.broker_slug)
    if broker is None or broker.snaptrade_slug is None:
        raise _err(404, "unknown_broker", "That brokerage is not supported.")
    if not _has_consent(db, user.id, "snaptrade"):
        raise _err(428, "consent_required", "Please accept the connection terms first.")
    creds = get_user_secret(db, user.id)
    if creds is None:
        raise _err(404, "not_found", "No link was started.")

    # Never trust the client: the authorization must be in this user's own
    # SnapTrade connection list.
    try:
        owned = snaptrade.list_connection_ids(creds[0], creds[1])
    except Exception as exc:
        logger.warning("linked snaptrade verify error code=%s", getattr(exc, "code", None) or type(exc).__name__)
        raise _err(502, "provider_error", "The provider could not complete the link. Try again later.")
    if body.authorization_id not in owned:
        raise _err(404, "not_found", "Connection not found.")

    existing = db.execute(
        select(LinkedConnection).where(
            LinkedConnection.provider == "snaptrade",
            LinkedConnection.provider_item_id == body.authorization_id,
        )
    ).scalars().first()
    if existing is not None:
        if existing.user_id != user.id:
            raise _err(404, "not_found", "Connection not found.")
        existing.status = "active"  # reconnect of a repaired connection
        existing.last_error_code = None
        db.commit()
        background.add_task(_background_sync, existing.id, snaptrade)
        return ExchangeOut(connection_id=existing.id)

    same_broker = db.execute(
        select(LinkedConnection.id).where(
            LinkedConnection.user_id == user.id,
            LinkedConnection.provider == "snaptrade",
            LinkedConnection.institution_id == broker.snaptrade_slug,
        ).limit(1)
    ).first()
    if same_broker is not None:
        raise _err(409, "already_linked", "You already linked this brokerage.")

    try:
        reserve_slot(db, "snaptrade")  # usage counter only; SnapTrade has no lifetime cap
        conn = LinkedConnection(
            user_id=user.id,
            provider="snaptrade",
            provider_item_id=body.authorization_id,
            credential_enc=crypto.seal(json.dumps({"user_id": creds[0]})),
            institution_id=broker.snaptrade_slug,
            institution_name=broker.name,
            broker_slug=broker.slug,
            status="active",
        )
        db.add(conn)
        db.flush()
        connection_id = conn.id
        db.commit()
    except SlotsFullError:
        db.rollback()
        raise _err(409, "slots_full", "Connections for this brokerage are full right now.")
    except IntegrityError:
        db.rollback()  # also undoes the slot reservation
        raise _err(409, "already_linked", "You already linked this brokerage.")
    except Exception as exc:
        db.rollback()
        logger.error("linked snaptrade persist failed code=%s", type(exc).__name__)
        raise _err(500, "persist_failed", "The link could not be saved. Please contact support.")

    background.add_task(_background_sync, connection_id, snaptrade)
    return ExchangeOut(connection_id=connection_id)


@router.get("/connections", response_model=list[ConnectionOut])
def list_connections(user=Depends(require_auth), db: Session = Depends(get_db)):
    rows = db.execute(
        select(LinkedConnection)
        .where(LinkedConnection.user_id == user.id, LinkedConnection.status != "pending")
        .order_by(LinkedConnection.created_at)
    ).scalars().all()
    return [
        ConnectionOut(
            id=c.id, provider=c.provider, broker_slug=c.broker_slug, institution_name=c.institution_name,
            status=c.status, last_synced_at=c.last_synced_at, history_ready=bool(c.history_ready),
        )
        for c in rows
    ]


@router.post("/connections/{connection_id}/sync", response_model=SyncOut)
async def sync_now(
    connection_id: str,
    request: Request,
    user=Depends(require_auth),
    db: Session = Depends(get_db),
    plaid: PlaidProvider = Depends(get_plaid_provider),
    snaptrade: SnapTradeProvider = Depends(get_snaptrade_provider),
):
    conn = await run_in_threadpool(_own_connection, db, connection_id, user.id)
    provider = _provider_for(conn, plaid, snaptrade)
    key = _sync_key(connection_id)
    if not await _set_once(request, key, SYNC_COOLDOWN_SECONDS):
        raise _err(429, "rate_limited", "This connection was synced recently. Try again in a few minutes.")
    # The cooldown stays only after a successful sync of an active connection,
    # so a user who has just repaired a broken one can retry at once.
    kept = False
    try:
        result = await run_in_threadpool(sync_connection, db, connection_id, provider=provider)
        kept = result.status == "active"
    finally:
        if not kept:
            await _clear_key(request, key)
    return SyncOut(holdings=result.holdings, transactions=result.transactions, status=result.status)


@router.delete("/connections/{connection_id}", status_code=204)
def delete_connection(
    connection_id: str,
    user=Depends(require_auth),
    db: Session = Depends(get_db),
    plaid: PlaidProvider = Depends(get_plaid_provider),
    snaptrade: SnapTradeProvider = Depends(get_snaptrade_provider),
):
    conn = _own_connection(db, connection_id, user.id)  # 404 for others' and pending rows
    off = conn.provider == "snaptrade" and not settings.SNAPTRADE_ENABLED
    provider = None if off else _provider_for(conn, plaid, snaptrade)
    if not remove_connection(db, connection_id, user.id, provider=provider, call_provider=not off):
        raise _err(404, "not_found", "Connection not found.")
    return Response(status_code=204)


@router.get("/holdings", response_model=HoldingsOut)
def get_holdings(user=Depends(require_auth), db: Session = Depends(get_db)):
    pairs = db.execute(
        select(LinkedAccount, LinkedConnection.institution_name)
        .join(LinkedConnection, LinkedConnection.id == LinkedAccount.connection_id)
        .where(LinkedConnection.user_id == user.id, LinkedConnection.status != "pending")
        .order_by(LinkedAccount.name)
    ).all()
    accounts = [a for a, _ in pairs]
    institution_of = {a.id: name for a, name in pairs}
    ids = [a.id for a in accounts]
    holdings = db.execute(
        select(LinkedHolding).where(LinkedHolding.account_id.in_(ids)).order_by(LinkedHolding.market_value.desc())
    ).scalars().all() if ids else []

    by_type: dict[str, float] = {}
    for h in holdings:
        if h.market_value is not None:
            by_type[h.security_type] = by_type.get(h.security_type, 0.0) + h.market_value
    return HoldingsOut(
        accounts=[
            AccountOut(id=a.id, connection_id=a.connection_id, name=a.name, type=a.type, subtype=a.subtype,
                       currency=a.currency, cash_value=a.cash_value, total_value=a.total_value)
            for a in accounts
        ],
        holdings=[
            HoldingOut(
                account_id=h.account_id, institution_name=institution_of.get(h.account_id), symbol=h.symbol, display_name=h.display_name,
                security_type=h.security_type, quantity=h.quantity, price=h.price,
                market_value=h.market_value, cost_basis=h.cost_basis, currency=h.currency,
                option_underlying=h.option_underlying, option_type=h.option_type,
                option_strike=h.option_strike, option_expiry=h.option_expiry, as_of=h.as_of,
            )
            for h in holdings
        ],
        totals=TotalsOut(
            market_value=sum(h.market_value or 0.0 for h in holdings),
            cash_value=sum(a.cash_value or 0.0 for a in accounts),
            by_type=by_type,
        ),
    )


@router.get("/transactions", response_model=list[TransactionOut])
def get_transactions(days: int = Query(90), user=Depends(require_auth), db: Session = Depends(get_db)):
    days = max(1, min(730, days))
    since = date.today() - timedelta(days=days)
    rows = db.execute(
        select(LinkedTransaction)
        .join(LinkedAccount, LinkedAccount.id == LinkedTransaction.account_id)
        .join(LinkedConnection, LinkedConnection.id == LinkedAccount.connection_id)
        .where(LinkedConnection.user_id == user.id, LinkedConnection.status != "pending",
               LinkedTransaction.date >= since)
        .order_by(LinkedTransaction.date.desc())
    ).scalars().all()
    return [
        TransactionOut(
            id=t.id, account_id=t.account_id, date=t.date, type=t.type, subtype=t.subtype, symbol=t.symbol,
            quantity=t.quantity, price=t.price, amount=t.amount, currency=t.currency,
        )
        for t in rows
    ]


def _run_webhook_handler(payload: dict) -> str:
    db = _session_factory()
    try:
        return handle_plaid_event(db, payload)
    finally:
        db.close()


def _run_snaptrade_handler(payload: dict) -> str:
    db = _session_factory()
    try:
        return handle_snaptrade_event(db, payload)
    finally:
        db.close()


@router.post("/plaid/webhook", include_in_schema=False)
async def plaid_webhook(
    request: Request,
    plaid_verification: str | None = Header(default=None, alias="Plaid-Verification"),
    key_lookup: Callable[[str], dict] = Depends(get_webhook_key_lookup),
):
    # Each forged kid costs a Plaid API call, so cap requests per IP before verifying.
    if not await _within_limit(request, f"linked:wh:{_client_ip(request)}", WEBHOOK_LIMIT_PER_MINUTE, 60):
        raise _err(429, "rate_limited", "Too many requests.")
    raw = await request.body()  # read once; the same bytes are verified and parsed
    try:
        await run_in_threadpool(verify_plaid_webhook, raw, plaid_verification, key_lookup=key_lookup)
    except WebhookAuthError:
        raise _err(401, "unauthorized", "Webhook could not be verified.")
    try:
        payload = json.loads(raw)
    except ValueError:
        raise _err(400, "bad_request", "Webhook body is not valid JSON.")
    if not isinstance(payload, dict):
        raise _err(400, "bad_request", "Webhook body is not valid JSON.")
    try:
        await asyncio.to_thread(_run_webhook_handler, payload)
    except Exception as exc:
        logger.error("linked webhook handler failed code=%s", type(exc).__name__)
        raise _err(500, "webhook_failed", "Webhook could not be processed.")
    return {"ok": True}


@router.post("/snaptrade/webhook", include_in_schema=False, dependencies=[Depends(_require_snaptrade)])
async def snaptrade_webhook(
    request: Request,
    signature: str | None = Header(default=None, alias="Signature"),
):
    if not await _within_limit(request, f"linked:wh:{_client_ip(request)}", WEBHOOK_LIMIT_PER_MINUTE, 60):
        raise _err(429, "rate_limited", "Too many requests.")
    raw = await request.body()  # read once; the same bytes are verified and parsed
    try:
        payload = verify_snaptrade_webhook(raw, signature, consumer_key=settings.SNAPTRADE_CONSUMER_KEY)
    except WebhookAuthError:
        raise _err(401, "unauthorized", "Webhook could not be verified.")
    try:
        await asyncio.to_thread(_run_snaptrade_handler, payload)
    except Exception as exc:
        logger.error("linked snaptrade webhook handler failed code=%s", type(exc).__name__)
        raise _err(500, "webhook_failed", "Webhook could not be processed.")
    return {"ok": True}
