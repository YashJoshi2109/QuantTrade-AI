"""Admin view of linked accounts: /api/v1/admin/linked/*

Metadata, never portfolios. Nothing here returns a holding, quantity, cost
basis, account name, balance or market value, and nothing returns or logs a
credential. Counts are fine. ``provider_item_id`` appears only in the
pending-removals list and the connection detail, because an operator needs it
to clean up in the provider's dashboard.

Authorization is the admin console's: every route depends on
``require_admin_console`` (anonymous 401, non-admin 404). Every change writes
one ``admin_audit_log`` row (actor, action, target, reason, no secrets) and one
``linked_events`` row. Nothing here frees a slot or lowers a user's counter.
"""
from __future__ import annotations

import logging
from datetime import timezone
from typing import Any, Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session, aliased

from app.api.admin import ReasonBody, audit, require_admin_console
from app.api import linked as linked_api
from app.config import settings
from app.db.database import get_db
from app.models.user import User
from app.services import admin_service as svc
from app.services.linked import access, crypto
from app.services.linked.delete import GIVE_UP_ATTEMPTS, remove_connection, try_remove_row
from app.services.linked.events import record_event
from app.services.linked.models import (
    LinkedAccessGrant, LinkedAccount, LinkedConnection, LinkedEvent, LinkedHolding,
    LinkedPendingRemoval, LinkedSetting, LinkedUserBudget, ProviderSlot,
)
from app.services.linked.readiness import linked_ready
from app.services.linked.slots import slots_left
from app.services.linked.sync import sync_connection

logger = logging.getLogger(__name__)

router = APIRouter(dependencies=[Depends(require_admin_console)])

Provider = Literal["plaid", "snaptrade"]
Status = Literal["active", "login_required", "pending_disconnect", "error", "revoked"]
SortKey = Literal["created_at", "last_synced_at", "institution", "status", "provider", "user"]
ACTIVITY_LIMIT = 100


def _err(status: int, code: str, message: str, **extra: Any) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message, **extra})


def _require_ready() -> None:
    if not linked_ready():
        raise _err(409, "not_ready", "Linked accounts are not ready, so nothing can be sent to the provider.")


def _user_out(u: Optional[User]) -> Optional[dict]:
    # Masked like the rest of the console; real addresses only through POST /users/reveal-emails.
    return None if u is None else {"id": u.id, "email_masked": svc.mask_email(u.email), "username": u.username}


def _mode_state(db: Session) -> dict:
    """``mode`` is None until an admin sets one; ``default_rule`` then names the legacy rule in force."""
    stored = access.stored_mode(db)
    if stored is None:
        return {"mode": None, "source": "default",
                "default_rule": "env_list" if access.env_user_ids() else "admins_only"}
    return {"mode": stored, "source": "setting", "default_rule": None}


def _plaid_remaining(db: Session) -> int:
    return slots_left(db, "plaid")


# ---- overview ----------------------------------------------------------------

@router.get("/overview")
def overview(db: Session = Depends(get_db)):
    ready = linked_ready()
    slots = []
    for provider in ("plaid", "snaptrade"):
        row = db.get(ProviderSlot, provider)
        used = row.used if row is not None else 0
        if provider == "plaid":
            slots.append({"provider": provider, "used": used, "limit": settings.PLAID_ITEM_LIMIT,
                          "remaining": slots_left(db, provider), "enabled": True})
        else:  # usage counter only, no lifetime cap
            slots.append({"provider": provider, "used": used, "limit": None, "remaining": None,
                          "enabled": bool(settings.SNAPTRADE_ENABLED)})
    by_status = dict(db.execute(
        select(LinkedConnection.status, func.count()).where(LinkedConnection.status != "pending")
        .group_by(LinkedConnection.status)
    ).all())
    in_progress = db.execute(
        select(func.count()).select_from(LinkedConnection).where(LinkedConnection.status == "pending")
    ).scalar_one()
    users_with = db.execute(
        select(func.count(func.distinct(LinkedConnection.user_id))).where(LinkedConnection.status != "pending")
    ).scalar_one()
    last_sync = db.execute(
        select(func.max(LinkedConnection.last_synced_at)).where(LinkedConnection.status != "pending")
    ).scalar_one_or_none()
    if last_sync is not None and last_sync.tzinfo is None:
        last_sync = last_sync.replace(tzinfo=timezone.utc)
    mode = _mode_state(db)
    return {
        "ready": ready,
        # Booleans only: which requirement is missing, never a value.
        "missing": {
            "flag": not settings.LINKED_ENABLED,
            "plaid_keys": not (settings.PLAID_CLIENT_ID and settings.PLAID_SECRET),
            "encryption_key": not crypto.keys_valid(),
        },
        "plaid_env": settings.PLAID_ENV,
        "snaptrade_enabled": bool(settings.SNAPTRADE_ENABLED),
        "transactions_enabled": bool(settings.LINKED_TRANSACTIONS_ENABLED),
        "slots": slots,
        "user_default_limit": settings.PLAID_USER_ITEM_LIMIT,
        "users_with_connection": users_with,
        "connections_total": sum(by_status.values()),
        "connections_by_status": by_status,
        "in_progress": in_progress,
        "pending_removals": db.execute(select(func.count()).select_from(LinkedPendingRemoval)).scalar_one(),
        # Newest successful sync of any kind (daily job, manual, webhook): the job keeps no run record.
        "last_sync_at": last_sync.isoformat() if last_sync else None,
        "access": {**mode, "env_listed_count": len(access.env_user_ids()),
                   "grants_count": db.execute(select(func.count()).select_from(LinkedAccessGrant)).scalar_one()},
    }


# ---- connections ---------------------------------------------------------------

def _counts():
    accounts = (select(LinkedAccount.connection_id.label("cid"), func.count(LinkedAccount.id).label("n"))
                .group_by(LinkedAccount.connection_id).subquery())
    holdings = (select(LinkedAccount.connection_id.label("cid"), func.count(LinkedHolding.id).label("n"))
                .join(LinkedHolding, LinkedHolding.account_id == LinkedAccount.id)
                .group_by(LinkedAccount.connection_id).subquery())
    return accounts, holdings


@router.get("/connections")
def list_connections(
    page: int = Query(1, ge=1, le=100_000),
    page_size: int = Query(25, ge=1, le=100),
    sort: SortKey = "created_at",
    order: Literal["asc", "desc"] = "desc",
    status: Optional[Status] = None,
    provider: Optional[Provider] = None,
    q: Optional[str] = Query(None, max_length=100),
    db: Session = Depends(get_db),
):
    accounts, holdings = _counts()
    # Pending rows are in-flight placeholders (no Item yet, no actions): counted on the overview, not listed.
    conds = [LinkedConnection.status != "pending"]
    if status:
        conds.append(LinkedConnection.status == status)
    if provider:
        conds.append(LinkedConnection.provider == provider)
    term = (q or "").strip().lower()
    if term:
        like = [func.lower(User.email).contains(term, autoescape=True),
                func.lower(User.username).contains(term, autoescape=True),
                func.lower(LinkedConnection.institution_name).contains(term, autoescape=True)]
        if term.isascii() and term.isdigit():
            like.append(User.id == int(term))
        conds.append(or_(*like))

    sort_col = {
        "created_at": LinkedConnection.created_at, "last_synced_at": LinkedConnection.last_synced_at,
        "institution": func.lower(LinkedConnection.institution_name), "status": LinkedConnection.status,
        "provider": LinkedConnection.provider, "user": func.lower(User.email),
    }[sort]
    ordering = [sort_col.asc() if order == "asc" else sort_col.desc(), LinkedConnection.id]

    base = select(LinkedConnection.id).join(User, User.id == LinkedConnection.user_id).where(*conds)
    total = db.execute(select(func.count()).select_from(base.subquery())).scalar_one()
    default_cap = settings.PLAID_USER_ITEM_LIMIT
    rows = db.execute(
        select(
            LinkedConnection, User,
            func.coalesce(accounts.c.n, 0), func.coalesce(holdings.c.n, 0),
            LinkedUserBudget.used, LinkedAccessGrant.limit_override,
        )
        .join(User, User.id == LinkedConnection.user_id)
        .outerjoin(accounts, accounts.c.cid == LinkedConnection.id)
        .outerjoin(holdings, holdings.c.cid == LinkedConnection.id)
        .outerjoin(LinkedUserBudget, (LinkedUserBudget.user_id == LinkedConnection.user_id)
                   & (LinkedUserBudget.provider == "plaid"))
        .outerjoin(LinkedAccessGrant, LinkedAccessGrant.user_id == LinkedConnection.user_id)
        .where(*conds).order_by(*ordering).limit(page_size).offset((page - 1) * page_size)
    ).all()
    items = [
        {
            "id": c.id, "user": _user_out(u), "institution_name": c.institution_name, "broker_slug": c.broker_slug,
            "provider": c.provider, "status": c.status,
            "created_at": c.created_at.isoformat() if c.created_at else None,
            "last_synced_at": c.last_synced_at.isoformat() if c.last_synced_at else None,
            "last_error_code": c.last_error_code, "accounts": n_acc, "holdings": n_hold,
            # The lifetime count and cap are Plaid's; SnapTrade has none.
            "user_budget_used": None if c.provider != "plaid" else (used or 0),
            "user_limit": None if c.provider != "plaid" else (override if override is not None else default_cap),
        }
        for c, u, n_acc, n_hold, used, override in rows
    ]
    return {"items": items, "total": total, "page": page, "page_size": page_size}


def _connection_or_404(db: Session, connection_id: str) -> LinkedConnection:
    conn = db.get(LinkedConnection, connection_id)
    if conn is None or conn.status == "pending":
        raise _err(404, "not_found", "Connection not found.")
    return conn


@router.get("/connections/{connection_id}")
def connection_detail(
    connection_id: str, request: Request, admin: User = Depends(require_admin_console),
    db: Session = Depends(get_db),
):
    """Metadata plus the provider item id (for manual cleanup). No accounts, holdings or credential."""
    conn = _connection_or_404(db, connection_id)
    user = db.get(User, conn.user_id)
    n_acc = db.execute(select(func.count()).select_from(LinkedAccount)
                       .where(LinkedAccount.connection_id == conn.id)).scalar_one()
    n_hold = db.execute(select(func.count()).select_from(LinkedHolding)
                        .join(LinkedAccount, LinkedAccount.id == LinkedHolding.account_id)
                        .where(LinkedAccount.connection_id == conn.id)).scalar_one()
    audit(db, admin, request, "linked.view_connection", "linked_connection", conn.id, None,
          {"provider": conn.provider})
    return {
        "id": conn.id, "user": _user_out(user), "provider": conn.provider, "provider_item_id": conn.provider_item_id,
        "institution_id": conn.institution_id, "institution_name": conn.institution_name,
        "broker_slug": conn.broker_slug, "status": conn.status, "history_ready": bool(conn.history_ready),
        "created_at": conn.created_at.isoformat() if conn.created_at else None,
        "last_synced_at": conn.last_synced_at.isoformat() if conn.last_synced_at else None,
        "last_error_code": conn.last_error_code, "accounts": n_acc, "holdings": n_hold,
    }


def _connection_facts(db: Session, connection_id: str) -> tuple[int, str, Optional[str]]:
    """Owner, provider and institution of a connection (404 if gone). Blocking: call off the loop."""
    conn = _connection_or_404(db, connection_id)
    return conn.user_id, conn.provider, conn.institution_name


def _record_admin_sync(db: Session, admin: User, request: Request, connection_id: str, owner_id: int,
                       prov_name: str, inst_name: Optional[str], status: str) -> None:
    """Event row, commit and audit row for an admin sync. Blocking: call off the loop."""
    db.expire_all()
    record_event(db, "admin_sync", user_id=owner_id, actor_user_id=admin.id, connection_id=connection_id,
                 provider=prov_name, institution_name=inst_name, detail=status)
    db.commit()
    audit(db, admin, request, "linked.sync", "linked_connection", connection_id, None,
          {"user_id": owner_id, "provider": prov_name, "result": status})


@router.post("/connections/{connection_id}/sync")
async def sync_now(
    connection_id: str, request: Request, admin: User = Depends(require_admin_console),
    db: Session = Depends(get_db),
    plaid=Depends(linked_api.get_plaid_provider), snaptrade=Depends(linked_api.get_snaptrade_provider),
):
    from starlette.concurrency import run_in_threadpool
    _require_ready()
    # Captured now: a concurrent removal must not turn the report below into a 500.
    # The lookup is a blocking DB call, so it runs off the event loop.
    owner_id, prov_name, inst_name = await run_in_threadpool(_connection_facts, db, connection_id)
    if prov_name == "snaptrade" and not settings.SNAPTRADE_ENABLED:
        raise _err(409, "provider_off", "SnapTrade is switched off, so nothing can be sent to it.")
    provider = snaptrade if prov_name == "snaptrade" else plaid
    # The users' cooldown applies to admins too: it protects the provider's per-call cost.
    key = linked_api._sync_key(connection_id)
    if not await linked_api._set_once(request, key, linked_api.SYNC_COOLDOWN_SECONDS):
        raise _err(429, "rate_limited", "This connection was synced recently. Try again in a few minutes.")
    succeeded = False
    try:
        result = await run_in_threadpool(sync_connection, db, connection_id, provider=provider)
        succeeded = result.status == "active"
    finally:
        if not succeeded:
            await linked_api._hold_key(request, key, linked_api.SYNC_FAILURE_COOLDOWN_SECONDS)
    await run_in_threadpool(_record_admin_sync, db, admin, request, connection_id, owner_id, prov_name,
                            inst_name, result.status)
    return {"status": result.status, "holdings": result.holdings, "transactions": result.transactions}


@router.post("/connections/{connection_id}/disconnect")
def disconnect(
    connection_id: str, body: ReasonBody, request: Request, admin: User = Depends(require_admin_console),
    db: Session = Depends(get_db),
    plaid=Depends(linked_api.get_plaid_provider), snaptrade=Depends(linked_api.get_snaptrade_provider),
):
    """Same removal as the user's own disconnect: provider first (or a pending record), then the
    stored data. The slot and the user's counter are never touched."""
    conn = _connection_or_404(db, connection_id)
    info = {"user_id": conn.user_id, "provider": conn.provider}  # ids only: no institution, no email
    off = conn.provider == "snaptrade" and not settings.SNAPTRADE_ENABLED
    provider = None if off else (snaptrade if conn.provider == "snaptrade" else plaid)
    if not remove_connection(db, connection_id, conn.user_id, provider=provider, actor_user_id=admin.id):
        raise _err(404, "not_found", "Connection not found.")
    audit(db, admin, request, "linked.disconnect", "linked_connection", connection_id, body.reason, info)
    return {"disconnected": True}


# ---- access ----------------------------------------------------------------------

def _grant_rows(db: Session) -> list[dict]:
    granter = aliased(User)
    rows = db.execute(
        select(LinkedAccessGrant, User, granter, LinkedUserBudget.used)
        .join(User, User.id == LinkedAccessGrant.user_id)
        .outerjoin(granter, granter.id == LinkedAccessGrant.granted_by)
        .outerjoin(LinkedUserBudget, (LinkedUserBudget.user_id == LinkedAccessGrant.user_id)
                   & (LinkedUserBudget.provider == "plaid"))
        .order_by(LinkedAccessGrant.granted_at.desc(), LinkedAccessGrant.user_id)
    ).all()
    return [
        {
            "user": _user_out(u), "granted_by": _user_out(g),
            "granted_at": gr.granted_at.isoformat() if gr.granted_at else None, "note": gr.note,
            "limit_override": gr.limit_override, "used": used or 0,
            "limit": gr.limit_override if gr.limit_override is not None else settings.PLAID_USER_ITEM_LIMIT,
        }
        for gr, u, g, used in rows
    ]


@router.get("/access")
def get_access(db: Session = Depends(get_db)):
    env_ids = sorted(access.env_user_ids())
    env_rows = []
    if env_ids:
        granted = {r.user_id for r in db.execute(select(LinkedAccessGrant.user_id)).all()}
        for u in db.execute(select(User).where(User.id.in_(env_ids)).order_by(User.id)).scalars():
            budget = db.get(LinkedUserBudget, (u.id, "plaid"))
            env_rows.append({"user": _user_out(u), "used": budget.used if budget else 0,
                             "limit": access.user_limit_override(db, u.id) or settings.PLAID_USER_ITEM_LIMIT,
                             "also_granted": u.id in granted})
    return {
        **_mode_state(db), "env_listed_count": len(env_ids), "plaid_env": settings.PLAID_ENV, "slots_remaining": _plaid_remaining(db),
        "user_default_limit": settings.PLAID_USER_ITEM_LIMIT,
        "grants": _grant_rows(db), "env_listed": env_rows,
    }


class ModeBody(BaseModel):
    mode: Literal["admins_only", "allowlist", "everyone"]
    reason: str = Field(..., min_length=5, max_length=2000)
    # Required when opening to everyone: the remaining-slot count the admin was shown.
    confirm_slots_remaining: Optional[int] = Field(None, ge=0)


@router.put("/access/mode")
def set_mode(
    body: ModeBody, request: Request, admin: User = Depends(require_admin_console), db: Session = Depends(get_db),
):
    before = _mode_state(db)
    remaining = _plaid_remaining(db)
    if body.mode == access.EVERYONE and not (before["source"] == "setting" and before["mode"] == access.EVERYONE):
        if body.confirm_slots_remaining != remaining:
            raise _err(409, "confirmation_required",
                       "Opening to everyone needs confirmation of the remaining connection slots.",
                       slots_remaining=remaining)
    if before["source"] == "setting" and before["mode"] == body.mode:
        return {"mode": body.mode, "source": "setting", "changed": False}
    row = db.get(LinkedSetting, access.MODE_KEY)
    try:
        if row is None:
            db.add(LinkedSetting(key=access.MODE_KEY, value=body.mode, updated_by=admin.id))
        else:
            row.value, row.updated_by = body.mode, admin.id
        db.flush()
    except IntegrityError:
        # Another admin set the first mode at the same moment: report what is stored now.
        db.rollback()
        return {**_mode_state(db), "changed": False}
    record_event(db, "admin_mode_changed", actor_user_id=admin.id, detail=f"{before['mode'] or 'default'}>{body.mode}")
    db.commit()
    audit(db, admin, request, "linked.mode_change", "linked_access", access.MODE_KEY, body.reason,
          {"before": before["mode"] or "default", "after": body.mode, "slots_remaining": remaining})
    return {"mode": body.mode, "source": "setting", "changed": True}


class GrantBody(BaseModel):
    user_id: Optional[int] = Field(None, ge=1)
    email: Optional[str] = Field(None, min_length=3, max_length=255)
    note: Optional[str] = Field(None, max_length=200)
    limit_override: Optional[int] = Field(None, ge=access.LIMIT_OVERRIDE_MIN, le=access.LIMIT_OVERRIDE_MAX)
    reason: str = Field(..., min_length=5, max_length=2000)  # written to the audit row

    @model_validator(mode="after")
    def _one_target(self):
        if (self.user_id is None) == (self.email is None):
            raise ValueError("give exactly one of user_id and email")
        return self


@router.put("/access/grants")
def add_grant(
    body: GrantBody, request: Request, admin: User = Depends(require_admin_console), db: Session = Depends(get_db),
):
    """Add a user to the allowlist, or update their note and limit. Idempotent."""
    if body.user_id is not None:
        user = db.get(User, body.user_id)
    else:
        user = db.execute(select(User).where(func.lower(User.email) == body.email.strip().lower())).scalars().first()
    if user is None:
        raise _err(404, "user_not_found", "No user matches that id or email.")
    grant = db.get(LinkedAccessGrant, user.id)
    created = grant is None
    changed = created
    if created:
        grant = LinkedAccessGrant(user_id=user.id, granted_by=admin.id, note=body.note,
                                  limit_override=body.limit_override)
        db.add(grant)
        try:
            db.flush()
        except IntegrityError:
            # Another admin added the same user a moment ago: report the stored row.
            db.rollback()
            grant = db.get(LinkedAccessGrant, user.id)
            return {"user": _user_out(user), "created": False, "changed": False,
                    "limit_override": grant.limit_override if grant else None}
    else:
        if "note" in body.model_fields_set and grant.note != body.note:
            grant.note, changed = body.note, True
        if "limit_override" in body.model_fields_set and grant.limit_override != body.limit_override:
            grant.limit_override, changed = body.limit_override, True
    if changed:
        record_event(db, "admin_grant_added" if created else "admin_grant_updated", user_id=user.id,
                     actor_user_id=admin.id, detail=f"limit={grant.limit_override}" if grant.limit_override else None)
        db.commit()
        audit(db, admin, request, "linked.grant_add" if created else "linked.grant_update", "user", user.id,
              body.reason, {"limit_override": grant.limit_override})
    return {"user": _user_out(user), "created": created, "changed": changed, "limit_override": grant.limit_override}


class GrantPatch(BaseModel):
    reason: str = Field(..., min_length=5, max_length=2000)
    limit_override: Optional[int] = Field(None, ge=access.LIMIT_OVERRIDE_MIN, le=access.LIMIT_OVERRIDE_MAX)
    note: Optional[str] = Field(None, max_length=200)


@router.patch("/access/grants/{user_id}")
def update_grant(
    user_id: int, body: GrantPatch, request: Request, admin: User = Depends(require_admin_console),
    db: Session = Depends(get_db),
):
    """Set (or clear, with null) one user's lifetime cap. Their counter is never touched."""
    grant = db.get(LinkedAccessGrant, user_id)
    if grant is None:
        raise _err(404, "not_found", "That user is not on the allowlist.")
    changed = False
    if "limit_override" in body.model_fields_set and grant.limit_override != body.limit_override:
        grant.limit_override, changed = body.limit_override, True
    if "note" in body.model_fields_set and grant.note != body.note:
        grant.note, changed = body.note, True
    if changed:
        record_event(db, "admin_grant_updated", user_id=user_id, actor_user_id=admin.id,
                     detail=f"limit={grant.limit_override}")
        db.commit()
        audit(db, admin, request, "linked.grant_update", "user", user_id, body.reason,
              {"limit_override": grant.limit_override})
    return {"user_id": user_id, "changed": changed, "limit_override": grant.limit_override}


@router.post("/access/grants/{user_id}/revoke")
def revoke_grant(
    user_id: int, body: ReasonBody, request: Request, admin: User = Depends(require_admin_console),
    db: Session = Depends(get_db),
):
    """Remove the grant. Existing connections keep working. Idempotent."""
    grant = db.get(LinkedAccessGrant, user_id)
    if grant is None:
        return {"user_id": user_id, "revoked": False}
    db.delete(grant)
    record_event(db, "admin_grant_revoked", user_id=user_id, actor_user_id=admin.id)
    db.commit()
    audit(db, admin, request, "linked.grant_revoke", "user", user_id, body.reason)
    return {"user_id": user_id, "revoked": True}


# ---- pending removals -----------------------------------------------------------------

@router.get("/pending-removals")
def pending_removals(db: Session = Depends(get_db)):
    rows = db.execute(
        select(LinkedPendingRemoval.id, LinkedPendingRemoval.provider, LinkedPendingRemoval.provider_item_id,
               LinkedPendingRemoval.attempts, LinkedPendingRemoval.last_error_code, LinkedPendingRemoval.created_at)
        .order_by(LinkedPendingRemoval.created_at)
    ).all()
    return {"items": [
        {"id": r.id, "provider": r.provider, "provider_item_id": r.provider_item_id, "attempts": r.attempts,
         "last_error_code": r.last_error_code, "gave_up": r.attempts >= GIVE_UP_ATTEMPTS,
         "created_at": r.created_at.isoformat() if r.created_at else None}
        for r in rows
    ]}


@router.post("/pending-removals/{removal_id}/retry")
def retry_removal(
    removal_id: str, request: Request, admin: User = Depends(require_admin_console), db: Session = Depends(get_db),
    plaid=Depends(linked_api.get_plaid_provider), snaptrade=Depends(linked_api.get_snaptrade_provider),
):
    _require_ready()
    row = db.get(LinkedPendingRemoval, removal_id)
    if row is None:
        raise _err(404, "not_found", "That removal is already cleared.")
    if row.provider == "snaptrade" and not settings.SNAPTRADE_ENABLED:
        raise _err(409, "provider_off", "SnapTrade is switched off, so nothing can be sent to it.")
    info = {"provider": row.provider, "provider_item_id": row.provider_item_id}
    try:
        cleared = try_remove_row(db, row, provider=snaptrade if row.provider == "snaptrade" else plaid)
    except SQLAlchemyError as exc:
        # Another admin (or the daily job) removed the row while this call ran.
        db.rollback()
        if db.get(LinkedPendingRemoval, removal_id) is None:
            raise _err(404, "not_found", "That removal is already cleared.")
        raise _err(409, "retry_conflict", "The removal changed while retrying. Reload and try again.") from exc
    record_event(db, "admin_removal_retry", actor_user_id=admin.id, provider=info["provider"],
                 detail="cleared" if cleared else "failed")
    db.commit()
    audit(db, admin, request, "linked.removal_retry", "linked_pending_removal", removal_id, None,
          {**info, "cleared": cleared})
    return {"cleared": cleared}


# ---- activity ------------------------------------------------------------------------------

@router.get("/activity")
def activity(db: Session = Depends(get_db)):
    actor = aliased(User)
    rows = db.execute(
        select(LinkedEvent, User, actor)
        .outerjoin(User, User.id == LinkedEvent.user_id)
        .outerjoin(actor, actor.id == LinkedEvent.actor_user_id)
        .order_by(LinkedEvent.created_at.desc(), LinkedEvent.id.desc()).limit(ACTIVITY_LIMIT)
    ).all()
    return {"items": [
        {"id": e.id, "created_at": e.created_at.isoformat() if e.created_at else None, "event_type": e.event_type,
         "user": _user_out(u), "actor": _user_out(a), "connection_id": e.connection_id, "provider": e.provider,
         "institution_name": e.institution_name, "detail": e.detail}
        for e, u, a in rows
    ]}
