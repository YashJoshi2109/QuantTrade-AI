"""
AWS Secrets Manager integration for QuantTrade AI.

Loads secrets from AWS Secrets Manager on startup and injects into os.environ.
Falls back to .env file for local development.
"""

import json
import logging
import os
import time
from typing import Optional

logger = logging.getLogger(__name__)
# At DEBUG botocore logs response bodies, which include SecretString.
logging.getLogger("botocore").setLevel(logging.WARNING)

# In-process cache of the application secret.
_secrets_cache: dict = {"data": None, "expires": 0}
_CACHE_TTL = 3600  # Re-fetch secrets every hour

# Names that, once in os.environ, make boto3 use another AWS identity or
# endpoint than the instance role. A stale AWS_BEARER_TOKEN_BEDROCK left in the
# application secret broke every Bedrock call on 2026-12-02 ("Authentication
# failed: Please make sure your API Key is valid"). Each name is injected from
# the secret only when its opt-in setting is on in the REAL process environment
# (snapshotted before the loop). A value already in the process environment is
# never touched. Log text is built only from the literals below, never from the
# secret payload.
_OPT_BEDROCK = "BEDROCK_API_KEY_AUTH"
_OPT_STATIC = "AWS_STATIC_CREDENTIALS_FROM_SECRET"
_BLOCKED_AWS_NAMES = {
    "AWS_BEARER_TOKEN_BEDROCK": _OPT_BEDROCK,
    "AWS_ACCESS_KEY_ID": _OPT_STATIC,
    "AWS_SECRET_ACCESS_KEY": _OPT_STATIC,
    "AWS_SESSION_TOKEN": _OPT_STATIC,
    "AWS_WEB_IDENTITY_TOKEN_FILE": _OPT_STATIC,
    "AWS_ROLE_ARN": _OPT_STATIC,
    "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI": _OPT_STATIC,
    "AWS_CONTAINER_CREDENTIALS_FULL_URI": _OPT_STATIC,
    "AWS_PROFILE": _OPT_STATIC,
    "AWS_SHARED_CREDENTIALS_FILE": _OPT_STATIC,
    "AWS_CONFIG_FILE": _OPT_STATIC,
}
_GUARDED_PREFIX = "AWS_ENDPOINT_URL"  # AWS_ENDPOINT_URL and AWS_ENDPOINT_URL_<SERVICE>
_OPT_IN_NAMES = (_OPT_BEDROCK, _OPT_STATIC)  # opt-ins come from the real environment only
_IGNORED_MESSAGE = (
    "%s is present in the AWS secret and was ignored: it would change which AWS identity or endpoint "
    "is used. Remove it from the secret, or set %s=1 to use it on purpose.")
_BLOCKED_RULES = tuple((name, opt, _IGNORED_MESSAGE % (name, opt)) for name, opt in _BLOCKED_AWS_NAMES.items())
_PREFIX_MESSAGE = _IGNORED_MESSAGE % (_GUARDED_PREFIX + "*", _OPT_STATIC)
_warned_ignored: set = set()


def _opted_in(setting: str) -> bool:
    return os.environ.get(setting, "").strip().lower() in ("1", "true", "yes", "on")


def _blocked_keys(loaded: dict) -> set:
    """Keys of the loaded secret that must not be injected. Logs one constant
    warning per guarded name; the loop variables here are module constants."""
    opted = {opt: _opted_in(opt) for opt in _OPT_IN_NAMES}   # real environment, before injection
    blocked = {k for k in _OPT_IN_NAMES if k in loaded}
    for name, opt, message in _BLOCKED_RULES:
        if name in loaded and not os.environ.get(name) and not opted[opt]:
            blocked.add(name)
            if name not in _warned_ignored:
                _warned_ignored.add(name)
                logger.warning(message)
    prefixed = {k for k in loaded if k.startswith(_GUARDED_PREFIX) and not os.environ.get(k)}
    if prefixed and not opted[_OPT_STATIC]:
        blocked |= prefixed
        if _GUARDED_PREFIX not in _warned_ignored:
            _warned_ignored.add(_GUARDED_PREFIX)
            logger.warning(_PREFIX_MESSAGE)
    return blocked


def load_secrets_from_aws(secret_name: str = "quanttrade/backend", region: str = "us-east-2") -> Optional[dict]:
    """Load secrets from AWS Secrets Manager. Returns dict of key-value pairs."""
    now = time.time()
    if _secrets_cache["data"] and now < _secrets_cache["expires"]:
        return _secrets_cache["data"]

    try:
        import boto3
        client = boto3.client("secretsmanager", region_name=region)
        response = client.get_secret_value(SecretId=secret_name)
        parsed = json.loads(response["SecretString"])
        num_keys = len(parsed)
        _secrets_cache["data"] = parsed
        _secrets_cache["expires"] = now + _CACHE_TTL
        logger.info("Loaded %d keys from AWS Secrets Manager", num_keys)
        return parsed
    except ImportError:
        logger.debug("boto3 not installed — using .env file")
        return None
    except Exception:
        logger.warning("Failed to load from AWS Secrets Manager — falling back to .env", exc_info=True)
        return None


def inject_aws_secrets():
    """Load secrets from AWS Secrets Manager and inject into os.environ.

    Only injects keys that are NOT already set in the environment,
    so explicit env vars and .env files take precedence.
    """
    # Local dev must not pull production secrets just because the developer's
    # shell happens to have AWS credentials (e.g. after `aws login`).
    if os.environ.get("APP_ENV", "").lower() in {"development", "dev", "local"}:
        logger.info("APP_ENV=development — skipping AWS Secrets Manager")
        return

    region = os.environ.get("AWS_REGION", "us-east-2")
    secret_name = os.environ.get("AWS_SECRET_NAME", "quanttrade/backend")

    loaded = load_secrets_from_aws(secret_name, region)
    if not loaded:
        return

    blocked = _blocked_keys(loaded)
    injected = 0
    total = len(loaded)
    differs: set = set()
    for key, value in loaded.items():
        # A nested JSON value (e.g. GOOGLE_ANALYTICS_SA_JSON stored as an
        # object, not a string) must stay JSON, not become a Python repr.
        if isinstance(value, (dict, list)):
            value = json.dumps(value)
        # An empty env value is unset: compose writes `KEY=${KEY:-}`, so a key
        # with no GitHub secret arrived as "" and shadowed Secrets Manager
        # (ALPACA_API_KEY, 2026-11-27).
        if key in blocked:
            continue
        if not os.environ.get(key):
            os.environ[key] = str(value)
            injected += 1
        elif os.environ[key] != str(value):
            differs.add(key)

    if differs:
        # The env (deploy-written .env from GitHub Actions secrets) wins. A key
        # rotated only in Secrets Manager is silently ignored, so name them.
        # Names are taken from the environment's own key list, never from the
        # secret payload, and values are never logged.
        names = sorted(name for name in list(os.environ) if name in differs)
        logger.warning(
            "Env overrides a different AWS Secrets Manager value for %d key(s): %s. "
            "Update the GitHub Actions secret too, or rotations will not take effect.",
            len(names),
            ", ".join(names),
        )

    logger.info("Injected %d secrets from AWS (skipped %d already set)", injected, total - injected)
