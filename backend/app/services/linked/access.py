"""Who may create NEW linked connections, and each user's lifetime cap.

Settable by an admin without a deploy. With no stored mode the rule is the one
the env list always gave: a non-empty ``LINKED_BETA_USER_IDS`` admits exactly
those users, an empty one admits admins only. Existing connections never
consult this module; it gates creation only. The global slot limit, the
per-user cap, consent and rate limits are separate checks that always apply.
"""
import logging

from sqlalchemy.orm import Session

from app.config import settings
from app.services.linked.models import LinkedAccessGrant, LinkedSetting

logger = logging.getLogger(__name__)

MODE_KEY = "access_mode"
ADMINS_ONLY, ALLOWLIST, EVERYONE = "admins_only", "allowlist", "everyone"
MODES = (ADMINS_ONLY, ALLOWLIST, EVERYONE)
LIMIT_OVERRIDE_MIN, LIMIT_OVERRIDE_MAX = 1, 5


def env_user_ids() -> set[int]:
    return {int(p) for p in settings.LINKED_BETA_USER_IDS.split(",") if p.strip().isascii() and p.strip().isdigit()}


def stored_mode(db: Session) -> str | None:
    """The admin-set mode, or None when none was set (legacy rule applies).

    A value that is not a known mode fails closed to ``admins_only``. So does a
    read failure in production: the legacy rule could admit env-listed users
    after an admin chose ``admins_only``. Outside production creation is open
    anyway, so the fallback there is irrelevant.
    """
    try:
        row = db.get(LinkedSetting, MODE_KEY)
    except Exception as exc:
        db.rollback()
        logger.warning("linked access mode read failed code=%s", type(exc).__name__)
        return ADMINS_ONLY if settings.PLAID_ENV == "production" else None
    if row is None:
        return None
    return row.value if row.value in MODES else ADMINS_ONLY


def may_create_links(db: Session, user, is_admin: bool) -> bool:
    """New connections only. Sandbox is open to everyone."""
    if settings.PLAID_ENV != "production":
        return True
    mode = stored_mode(db)
    if mode is None:  # exactly the behavior before this setting existed
        allowed = env_user_ids()
        return user.id in allowed if allowed else is_admin
    if mode == EVERYONE:
        return bool(getattr(user, "is_verified", False)) or is_admin
    if is_admin:
        return True
    if mode == ALLOWLIST:
        return user.id in env_user_ids() or db.get(LinkedAccessGrant, user.id) is not None
    return False


def user_limit_override(db: Session, user_id: int) -> int | None:
    grant = db.get(LinkedAccessGrant, user_id)
    value = grant.limit_override if grant is not None else None
    if value is None:
        return None
    return max(LIMIT_OVERRIDE_MIN, min(LIMIT_OVERRIDE_MAX, int(value)))
