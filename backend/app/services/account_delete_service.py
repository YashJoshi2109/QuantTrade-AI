"""
Delete user account: cancel Stripe subscription, remove billing rows, delete user.
"""
from __future__ import annotations

import logging
import stripe
from sqlalchemy.orm import Session

from app.config import settings
from app.models.api_usage import APIUsage
from app.models.billing import BillingCustomer, ConnectedAccount, Subscription
from app.models.user import User

logger = logging.getLogger("account_delete")


def _stripe_ready() -> bool:
    return bool(getattr(settings, "STRIPE_SECRET_KEY", None))


def delete_user_account(db: Session, user: User) -> None:
    user_id = user.id

    if _stripe_ready():
        stripe.api_key = settings.STRIPE_SECRET_KEY
        sub = (
            db.query(Subscription)
            .filter(Subscription.user_id == user_id)
            .one_or_none()
        )
        if sub and sub.stripe_subscription_id:
            try:
                stripe.Subscription.delete(sub.stripe_subscription_id)
            except Exception as exc:
                logger.warning(
                    "Stripe subscription delete failed user_id=%s: %s",
                    user_id,
                    exc,
                )

    # Best-effort and first: it commits per connection, so it must run before
    # any pending ORM deletes below; it never rolls back the caller's work.
    try:
        from app.services.linked.delete import remove_all_for_user

        remove_all_for_user(db, user_id)
    except Exception as exc:
        # Nothing of ours is pending here; a failed statement would otherwise
        # leave the session (on Postgres, the transaction) unusable.
        db.rollback()
        logger.warning("Linked cleanup failed user_id=%s: %s", user_id, type(exc).__name__)

    # Keep only event type, provider and time of the user's lifecycle events: drop what could
    # identify the connection. Best effort; it must not block the deletion.
    try:
        from app.services.linked.models import LinkedEvent

        db.query(LinkedEvent).filter(LinkedEvent.user_id == user_id).update(
            {LinkedEvent.institution_name: None, LinkedEvent.connection_id: None}, synchronize_session=False)
        db.commit()
    except Exception as exc:
        db.rollback()
        logger.warning("Linked event scrub failed user_id=%s: %s", user_id, type(exc).__name__)

    db.query(Subscription).filter(Subscription.user_id == user_id).delete()
    db.query(BillingCustomer).filter(BillingCustomer.user_id == user_id).delete()
    db.query(ConnectedAccount).filter(ConnectedAccount.user_id == user_id).delete()
    db.query(APIUsage).filter(APIUsage.user_id == user_id).delete()

    db.delete(user)
    db.commit()
