"""Email alerts are Pro-only and must follow the same tier rules as the rest of
the app (resolve_tier): admin > admin plan override > Stripe entitlement."""
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool


@pytest.fixture
def db(monkeypatch):
    from app.db.database import Base
    from app.models.billing import Subscription
    from app.models.user import User
    from app.models.admin import UserAccountControl
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(bind=eng, tables=[User.__table__, Subscription.__table__, UserAccountControl.__table__])
    s = sessionmaker(bind=eng)()
    s.add_all([
        User(id=1, email="paid@example.com", username="paid", is_verified=True),
        User(id=2, email="granted@example.com", username="granted", is_verified=True),
        User(id=3, email="free@example.com", username="free", is_verified=True),
        User(id=4, email="downgraded@example.com", username="down", is_verified=True),
    ])
    s.commit()
    from app.services import billing_service
    monkeypatch.setattr(billing_service, "is_premium", lambda db, uid: uid in (1, 4))   # Stripe-paid: 1 and 4
    s.add_all([
        Subscription(user_id=1, stripe_subscription_id="sub_1", status="active", price_id="price_m"),
        Subscription(user_id=4, stripe_subscription_id="sub_4", status="active", price_id="price_m"),
        UserAccountControl(user_id=2, plan_override="pro"),
        UserAccountControl(user_id=4, plan_override="free"),
    ])
    s.commit()
    yield s
    s.close()


def test_price_alert_email_follows_resolve_tier(db):
    from app.services.price_alert_service import _user_can_email
    assert _user_can_email(db, 1) == "paid@example.com"        # Stripe Pro
    assert _user_can_email(db, 2) == "granted@example.com"     # admin-granted Pro (was skipped before)
    assert _user_can_email(db, 3) is None                      # free
    assert _user_can_email(db, 4) is None                      # override "free" beats Stripe


def test_watchlist_alert_recipients_follow_resolve_tier(db):
    from app.services.billing_service import email_alert_user_ids
    assert sorted(email_alert_user_ids(db)) == [1, 2]
