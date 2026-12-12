"""Readiness gate for linked accounts.

Plaid counts an Item at token exchange and never frees it, so the feature must
be off unless everything a successful link needs is configured: the flag, the
Plaid credentials and valid credential-sealing keys. Imports nothing heavy.
"""
from app.config import settings
from app.services.linked import crypto


def linked_ready() -> bool:
    return bool(
        settings.LINKED_ENABLED
        and settings.PLAID_CLIENT_ID
        and settings.PLAID_SECRET
        and crypto.keys_valid()
    )
