"""
Billing service utilities

Implementation Notes:
- Centralizes Stripe-related persistence logic
- Provides helper for premium access checks
"""

from datetime import datetime, timezone
from typing import List, Optional

from sqlalchemy.orm import Session

from app.config import settings
from app.models.billing import BillingCustomer, Subscription, BillingEvent
from app.models.user import User


def get_or_create_billing_customer(
    db: Session, user: User, stripe_customer_id: Optional[str] = None
) -> BillingCustomer:
    """
    Ensure a BillingCustomer exists for the given user.
    If a Stripe customer ID is provided, it is used; otherwise caller must
    create the Stripe customer first and then pass the ID here.
    """
    billing_customer = (
        db.query(BillingCustomer).filter(BillingCustomer.user_id == user.id).first()
    )
    if billing_customer:
        return billing_customer

    if not stripe_customer_id:
        raise ValueError("stripe_customer_id is required to create BillingCustomer")

    billing_customer = BillingCustomer(
        user_id=user.id,
        stripe_customer_id=stripe_customer_id,
    )
    db.add(billing_customer)
    db.commit()
    db.refresh(billing_customer)
    return billing_customer


def upsert_subscription_from_stripe(
    db: Session,
    user: User,
    stripe_subscription: dict,
) -> Subscription:
    """
    Create or update a Subscription record from a Stripe subscription object.
    """
    sub_id = stripe_subscription["id"]
    status = stripe_subscription.get("status", "unknown")
    cancel_at_period_end = bool(stripe_subscription.get("cancel_at_period_end", False))
    current_period_end_ts = stripe_subscription.get("current_period_end")
    current_period_end: Optional[datetime] = None
    if current_period_end_ts:
        current_period_end = datetime.fromtimestamp(
            current_period_end_ts, tz=timezone.utc
        )

    # Get first price on the subscription
    items = stripe_subscription.get("items", {}).get("data", []) or []
    price_id = None
    if items:
        price = items[0].get("price") or {}
        price_id = price.get("id")
    if not price_id:
        price_id = stripe_subscription.get("plan", {}).get("id", "")

    subscription = (
        db.query(Subscription)
        .filter(Subscription.user_id == user.id)
        .one_or_none()
    )
    if subscription is None:
        subscription = Subscription(
            user_id=user.id,
            stripe_subscription_id=sub_id,
            status=status,
            price_id=price_id or "",
            current_period_end=current_period_end,
            cancel_at_period_end=cancel_at_period_end,
        )
        db.add(subscription)
    else:
        subscription.stripe_subscription_id = sub_id
        subscription.status = status
        subscription.price_id = price_id or subscription.price_id
        subscription.current_period_end = current_period_end
        subscription.cancel_at_period_end = cancel_at_period_end

    db.commit()
    db.refresh(subscription)
    return subscription


def billing_event_exists(db: Session, stripe_event_id: str) -> bool:
    """True if this Stripe event id was already fully processed (row present)."""
    return (
        db.query(BillingEvent)
        .filter(BillingEvent.stripe_event_id == stripe_event_id)
        .one_or_none()
        is not None
    )


def mark_billing_event_processed(
    db: Session, stripe_event_id: str, event_type: str
) -> None:
    """
    Persist webhook completion after handlers succeed.

    Must only be called after subscription/customer updates commit successfully.
    Concurrent duplicate deliveries may raise IntegrityError (unique stripe_event_id).
    """
    event = BillingEvent(stripe_event_id=stripe_event_id, type=event_type)
    db.add(event)
    db.commit()


def subscription_entitled(subscription: Optional[Subscription]) -> bool:
    """
    True when the user should be treated as having a paid subscription (Pro UI, alerts).
    Aligns with GET /billing/subscription has_active: active, trialing, or past_due
    within the current period.
    """
    if not subscription:
        return False
    if subscription.status not in ("active", "trialing", "past_due"):
        return False
    if subscription.current_period_end is None:
        return True
    end = subscription.current_period_end
    if end.tzinfo is None:  # column is naive DateTime storing UTC
        end = end.replace(tzinfo=timezone.utc)
    return end > datetime.now(timezone.utc)


def plan_label_for_price_id(price_id: Optional[str]) -> str:
    if not price_id:
        return "QuantTrade Pro"
    mid = getattr(settings, "STRIPE_PRICE_PLUS_MONTHLY", None) or ""
    yr = getattr(settings, "STRIPE_PRICE_PLUS_YEARLY", None) or ""
    if mid and price_id == mid:
        return "QuantTrade Pro — Monthly"
    if yr and price_id == yr:
        return "QuantTrade Pro — Yearly"
    return "QuantTrade Pro"


def is_premium(db: Session, user_id: int) -> bool:
    """Pro entitlement for quotas and premium features (includes trialing and past_due in-period)."""
    subscription = (
        db.query(Subscription)
        .filter(Subscription.user_id == user_id)
        .one_or_none()
    )
    return subscription_entitled(subscription)



# ── Pro email alerts: one entitlement rule for every alert emailer ───────────

def email_alerts_entitled(db: Session, user: "User") -> bool:
    """Pro email alerts follow the app-wide tier rule (resolve_tier): admin >
    admin plan override (either way) > Stripe entitlement. Checking the Stripe
    row alone skipped admin-granted Pro and ignored a "free" override."""
    from app.api.ai_quota import resolve_tier
    return resolve_tier(db, user) in ("pro", "admin")


def email_alert_user_ids(db: Session) -> List[int]:
    """Users who should receive Pro email alerts: candidates are Stripe
    subscribers, admin-granted Pro accounts and admins; each is then checked
    with ``email_alerts_entitled`` so overrides apply in both directions."""
    from app.models.admin import UserAccountControl
    from app.models.billing import Subscription
    from app.models.user import User

    ids = {uid for (uid,) in db.query(Subscription.user_id).all()}
    ids |= {uid for (uid,) in db.query(UserAccountControl.user_id).filter(UserAccountControl.plan_override == "pro").all()}
    try:
        from app.config import settings
        admins = [e.strip().lower() for e in (getattr(settings, "ADMIN_EMAILS", "") or "").split(",") if e.strip()]
        if admins:
            ids |= {uid for (uid,) in db.query(User.id).filter(User.email.in_(admins)).all()}
    except Exception:  # noqa: BLE001
        pass
    out: List[int] = []
    for uid in sorted(ids):
        user = db.query(User).filter(User.id == uid).first()
        if user and user.email and email_alerts_entitled(db, user):
            out.append(uid)
    return out
