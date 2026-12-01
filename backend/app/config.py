"""
Application configuration
"""
import logging
import os
from pathlib import Path
from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from typing import Literal, Optional

# Always load backend/.env (not cwd) so `uvicorn` from repo root still picks up keys
_BACKEND_ROOT = Path(__file__).resolve().parent.parent
_BACKEND_ENV_FILE = _BACKEND_ROOT / ".env"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(_BACKEND_ENV_FILE),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=True,
    )

    # Database (use postgresql+psycopg:// for psycopg3)
    # Sourced from env / AWS Secrets Manager (quanttrade/backend)
    DATABASE_URL: Optional[str] = None
    
    # JWT Auth (should be set via environment variable in production)
    # Default secret key (override with SECRET_KEY env var for production)
    SECRET_KEY: str = os.getenv("SECRET_KEY", "")  # REQUIRED in prod; see __init__
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 30
    ALLOWED_ORIGINS: str = ""
    
    # API Keys
    OPENAI_API_KEY: Optional[str] = None
    ANTHROPIC_API_KEY: Optional[str] = None
    FAL_API_KEY: Optional[str] = None   # fal.ai image generation
    ELEVENLABS_API_KEY: Optional[str] = None
    ELEVENLABS_MODEL_ID: str = "eleven_multilingual_v2"
    ELEVENLABS_VOICE_NARRATOR: Optional[str] = None
    ELEVENLABS_VOICE_KNIGHT: Optional[str] = None
    ELEVENLABS_VOICE_SCHOLAR: Optional[str] = None
    ELEVENLABS_VOICE_MERCHANT: Optional[str] = None
    ELEVENLABS_VOICE_NOBLE: Optional[str] = None
    ELEVENLABS_VOICE_SAGE: Optional[str] = None
    GROK_API_KEY: Optional[str] = None  # xAI Grok LLM (OpenAI-compatible API)
    ALPHA_VANTAGE_API_KEY: Optional[str] = None
    BYTEZ_API_KEY: Optional[str] = None
    FINNHUB_API_KEY: Optional[str] = None
    SEC_API_KEY: Optional[str] = None  # sec-api.io for SEC filings
    NEWSAPI_KEY: Optional[str] = None  # NewsAPI.org for real-time news
    TWELVEDATA_API_KEY: Optional[str] = None  # Twelve Data for real-time quotes (800 credits/day free)
    FMP_API_KEY: Optional[str] = None         # Financial Modeling Prep — 250 calls/day
    EODHD_API_KEY: Optional[str] = None       # EOD Historical Data — exchange info + EOD quotes
    APILAYER_CURRENCY_KEY: Optional[str] = None  # ApiLayer currency exchange rates
    MARKETSTACK_API_KEY: Optional[str] = None    # Marketstack global stock data
    OPENFIGI_API_KEY: Optional[str] = None       # OpenFIGI real-time stock info

    # Alpaca Markets — free historical data for backtesting + candlesticks
    ALPACA_API_KEY: Optional[str] = None
    ALPACA_SECRET_KEY: Optional[str] = None
    ALPACA_BASE_URL: str = "https://paper-api.alpaca.markets"  # paper trading default

    # Robinhood — US stock quotes fallback (requires account credentials)
    ROBINHOOD_USERNAME: Optional[str] = None
    ROBINHOOD_PASSWORD: Optional[str] = None
    ROBINHOOD_MFA_CODE: Optional[str] = None  # Optional: TOTP or SMS code

    # Linked accounts (read-only brokerage/bank connections: Plaid live, SnapTrade later)
    # Off unless set: a deploy without the keys must never expose the feature.
    LINKED_ENABLED: bool = False
    LINKED_TOKEN_KEYS: str = ""  # comma-separated Fernet keys; first encrypts, all decrypt
    PLAID_CLIENT_ID: str = ""
    PLAID_SECRET: str = ""
    PLAID_ENV: Literal["sandbox", "production"] = "sandbox"
    PLAID_ITEM_LIMIT: int = 10  # lifetime Items for the whole Plaid account
    PLAID_USER_ITEM_LIMIT: int = 2  # lifetime Items one user may spend
    # Production only: comma-separated user ids allowed to create new links
    # (empty = admins only). Ignored in sandbox.
    LINKED_BETA_USER_IDS: str = ""
    PLAID_WEBHOOK_URL: str = ""
    PLAID_REDIRECT_URI: str = ""
    LINKED_TRANSACTIONS_ENABLED: bool = False
    SNAPTRADE_ENABLED: bool = False
    SNAPTRADE_CLIENT_ID: str = ""
    SNAPTRADE_CONSUMER_KEY: str = ""

    @field_validator("PLAID_ENV", mode="before")
    @classmethod
    def _normalize_plaid_env(cls, value):
        # "Sandbox" or "production " must not stop the whole backend; anything
        # that is still not sandbox/production fails validation as before.
        return value.strip().lower() if isinstance(value, str) else value

    @field_validator("LINKED_ENABLED", "LINKED_TRANSACTIONS_ENABLED", "SNAPTRADE_ENABLED", mode="before")
    @classmethod
    def _tolerant_flag(cls, value, info):
        # A blank or misspelled flag must not stop the backend: fail closed (False).
        if isinstance(value, bool):
            return value
        text = str(value).strip().lower() if value is not None else ""
        if text in ("1", "true", "yes", "on", "t", "y"):
            return True
        if text in ("0", "false", "no", "off", "f", "n"):
            return False
        logging.getLogger(__name__).warning("invalid %s setting, using False", info.field_name)
        return False

    @field_validator("PLAID_ITEM_LIMIT", "PLAID_USER_ITEM_LIMIT", mode="before")
    @classmethod
    def _tolerant_limit(cls, value, info):
        # A typo in a limit must not stop the backend: fall back to the default.
        default = cls.model_fields[info.field_name].default
        try:
            number = int(str(value).strip()) if not isinstance(value, bool) else -1
        except (TypeError, ValueError):
            number = -1
        if number < 0:
            logging.getLogger(__name__).warning(
                "invalid %s setting, using default %s", info.field_name, default
            )
            return default
        return number

    # Public.com — real-time quotes, option chains, batch pricing
    PUBLIC_API_SECRET_KEY: Optional[str] = None
    STRIPE_SECRET_KEY: Optional[str] = None
    STRIPE_PUBLISHABLE_KEY: Optional[str] = None
    STRIPE_WEBHOOK_SECRET: Optional[str] = None
    STRIPE_CONNECT_THIN_WEBHOOK_SECRET: Optional[str] = None
    STRIPE_CONNECT_SUBSCRIPTION_PRICE_ID: Optional[str] = None
    
    # Global Monitor API Keys
    GROQ_API_KEY: Optional[str] = None  # Groq LLM for threat classification
    OPENROUTER_API_KEY: Optional[str] = None # AI fallback
    ACLED_API_KEY: Optional[str] = None  # Legacy API Key
    ACLED_EMAIL: Optional[str] = None    # ACLED OAuth Email
    ACLED_PASSWORD: Optional[str] = None # ACLED OAuth Password
    UPSTASH_REDIS_URL: Optional[str] = None  # Upstash Redis for deduplication
    UPSTASH_REDIS_TOKEN: Optional[str] = None
    FRED_API_KEY: Optional[str] = None  # Federal Reserve Economic Data
    EIA_API_KEY: Optional[str] = None   # US Energy Information Administration
    USGS_API_KEY: Optional[str] = None  # USGS Earthquake data (optional, public API)
    NASA_API_KEY: Optional[str] = None  # Generic NASA Key
    NASA_FIRMS_API_KEY: Optional[str] = None # NASA FIRMS Specific
    CLOUDFLARE_RADAR_TOKEN: Optional[str] = None # Internet outages
    TURNSTILE_SECRET_KEY: Optional[str] = None  # Cloudflare Turnstile CAPTCHA secret
    GUARDIAN_API_KEY: Optional[str] = None  # The Guardian Open Platform (free "test" key works)
    OPENSKY_USERNAME: Optional[str] = None
    OPENSKY_PASSWORD: Optional[str] = None
    AVIATIONSTACK_API_KEY: Optional[str] = None
    AISSTREAM_API_KEY: Optional[str] = None   # AIS Stream API Key

    # Reddit API (community content ingestion)
    REDDIT_CLIENT_ID: Optional[str] = None
    REDDIT_CLIENT_SECRET: Optional[str] = None
    REDDIT_USER_AGENT: str = "QuantTrade-AI/1.0 (community content aggregation)"

    # Google OAuth
    GOOGLE_CLIENT_ID: Optional[str] = None
    GOOGLE_CLIENT_SECRET: Optional[str] = None

    # Google Analytics 4 Real-Time (service account)
    GA4_PROPERTY_ID: Optional[str] = None  # e.g. "properties/123456789"
    GA4_CREDENTIALS_JSON: Optional[str] = None  # path to service-account JSON or inline JSON

    # Live visitors (navbar): prefer GA4, or Cloudflare when GA is blocked / unavailable
    # auto = GA4 if configured, else Cloudflare Worker URL, else Cloudflare GraphQL zone stats
    LIVE_VISITORS_SOURCE: str = "auto"  # auto | ga4 | cloudflare_graphql | cloudflare_worker
    CLOUDFLARE_ZONE_TAG: Optional[str] = None  # Zone ID (hex) from Cloudflare dashboard — GraphQL filter zoneTag
    CLOUDFLARE_ANALYTICS_TOKEN: Optional[str] = None  # API token: Zone.Analytics Read (or Account analytics)
    CLOUDFLARE_LIVE_VISITORS_URL: Optional[str] = None  # e.g. https://live-count.your-account.workers.dev (JSON {"count": n})
    CLOUDFLARE_LIVE_VISITORS_SECRET: Optional[str] = None  # Optional Authorization: Bearer … for Worker

    # WebAuthn / Passkey (production: set WEBAUTHN_RP_ID + WEBAUTHN_ORIGINS to your real hostname(s))
    WEBAUTHN_RP_ID: str = os.getenv("WEBAUTHN_RP_ID", "localhost")
    # Single origin (dev); production should set WEBAUTHN_ORIGINS instead or in addition
    WEBAUTHN_ORIGIN: str = os.getenv("WEBAUTHN_ORIGIN", "http://localhost:3001")
    # Comma-separated allowed origins for verify_registration_response / verify_authentication_response
    WEBAUTHN_ORIGINS: str = os.getenv("WEBAUTHN_ORIGINS", "http://localhost:3000,http://localhost:3001")

    # Email — Brevo (https://www.brevo.com) + optional Resend fallback (https://resend.com)
    BREVO_API_KEY: Optional[str] = None
    BREVO_FROM_EMAIL: str = "QuantTrade AI <noreply@quanttrade.us>"
    RESEND_API_KEY: Optional[str] = None
    RESEND_FROM_EMAIL: Optional[str] = None  # e.g. QuantTrade AI <notify@yourdomain.com>
    
    # Data sources
    DEFAULT_SYMBOLS: str = "AAPL,MSFT,GOOGL,AMZN,TSLA,META,NVDA,JPM,V,JNJ"

    # Billing / Pricing
    APP_URL: str = os.getenv("APP_URL", "https://quanttrade.us")
    # Optional HTTPS URL for Stripe Customer Portal return (e.g. https://www.quanttrade.us/settings).
    # Use when APP_URL is http://localhost but Stripe (live) rejects non-HTTPS return_url.
    BILLING_PORTAL_RETURN_URL: Optional[str] = None
    STRIPE_PRICE_PLUS_MONTHLY: Optional[str] = None
    STRIPE_PRICE_PLUS_YEARLY: Optional[str] = None
    # Optional: Dashboard → Settings → Billing → Customer portal → copy Configuration ID (bpc_...)
    # Required if the default portal was never saved / activated for this Stripe account.
    STRIPE_BILLING_PORTAL_CONFIGURATION_ID: Optional[str] = None
    # Welcome email + Checkout: customer-facing promotion code (not the promo_ API id)
    STRIPE_WELCOME_PROMO_CUSTOMER_CODE: str = os.getenv(
        "STRIPE_WELCOME_PROMO_CUSTOMER_CODE", "QUANTTRADE"
    )
    STRIPE_WELCOME_PROMO_AMOUNT_LABEL: str = os.getenv(
        "STRIPE_WELCOME_PROMO_AMOUNT_LABEL", "$15"
    )
    
    # Vector DB
    VECTOR_STORE_BACKEND: str = "pgvector"  # or "qdrant"
    QDRANT_URL: str = "http://localhost:6333"
    QDRANT_API_KEY: Optional[str] = None
    COHERE_API_KEY: Optional[str] = None  # Reranking (Cohere Rerank v3)
    CHROMA_PERSIST_DIR: str = "./chroma_db"
    
    # Celery/Redis
    CELERY_BROKER_URL: str = "redis://localhost:6379/0"
    CELERY_RESULT_BACKEND: str = "redis://localhost:6379/0"
    REDIS_URL: str = "redis://localhost:6379"  # For general caching
    
    # Object Storage (Cloudflare R2 — S3-compatible)
    S3_ENDPOINT: Optional[str] = None       # https://<account_id>.r2.cloudflarestorage.com
    S3_ACCESS_KEY: Optional[str] = None
    S3_SECRET_KEY: Optional[str] = None
    S3_BUCKET: Optional[str] = "quanttrade-uploads"
    S3_PUBLIC_URL: Optional[str] = None     # Public R2.dev URL or custom domain for image serving
    USE_LOCAL_STORAGE: bool = True           # Auto-disabled when S3_ENDPOINT is set
    LOCAL_STORAGE_PATH: str = "./storage"
    
    # Admin
    ADMIN_EMAILS: str = ""  # comma-separated list
    # Optional read-only DB role for the admin database explorer (defense in depth).
    ADMIN_DB_READONLY_URL: Optional[str] = None
    # Admin Traffic page (GA4 Data API + Search Console). Key JSON never logged.
    GA4_PROPERTY_ID: Optional[str] = None
    GSC_SITE_URL: Optional[str] = None
    GOOGLE_ANALYTICS_SA_JSON: Optional[str] = None

    # App settings
    DEBUG: bool = True
    LOG_LEVEL: str = "INFO"
    # DEBUG only: if Brevo fails, log OTP to server logs and treat send as OK (local dev)
    EMAIL_DEV_LOG_OTP: bool = False

    def __init__(self, **values):
        super().__init__(**values)
        db_url = self.DATABASE_URL or ""

        if db_url and not db_url.startswith("postgresql+psycopg://"):
            if db_url.startswith("postgresql://"):
                db_url = db_url.replace("postgresql://", "postgresql+psycopg://", 1)

        if not db_url:
            # Don't crash at startup - allow /health to respond for container probes.
            # DB-dependent routes will fail with a clear error when first used.
            print("⚠️ WARNING: DATABASE_URL not set - DB features will fail (expected from AWS Secrets Manager quanttrade/backend).")

        self.DATABASE_URL = db_url or ""

        if not self.SECRET_KEY:
            # Never fall back to a known constant (anyone could forge JWTs).
            # Ephemeral key: sessions reset on restart and differ per worker,
            # so this is only acceptable for local dev.
            import secrets as _secrets
            self.SECRET_KEY = _secrets.token_hex(32)
            print("⚠️ WARNING: SECRET_KEY not set — using an ephemeral random key. Set SECRET_KEY in production.")


settings = Settings()


# ─── LLM provider layer (app/services/llm) ────────────────────────────────────
# Read from os.environ at call time, not at import: AWS Secrets Manager values
# are injected into os.environ by app.main before most modules run, and an
# operator can flip a kill switch without a code change.  Every value is
# tolerant: blank or invalid input falls back to the default and logs once.
# Nothing here is required; with no new configuration the layer uses the
# defaults below (documented in docs/llm-provider.md).

from dataclasses import dataclass as _dataclass, field as _field  # noqa: E402

_LLM_WARNED: set = set()


def _llm_warn(name: str, raw: str, default) -> None:
    if name not in _LLM_WARNED:
        _LLM_WARNED.add(name)
        logging.getLogger("llm").warning("invalid %s setting, using default %s", name, default)


def _llm_str(name: str, default: str) -> str:
    raw = os.environ.get(name, "")
    return raw.strip() or default


def _llm_float(name: str, default: float, lo: float, hi: float) -> float:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        _llm_warn(name, raw, default)
        return default
    if not (lo <= value <= hi):
        _llm_warn(name, raw, default)
        return default
    return value


def _llm_int(name: str, default: int, lo: int, hi: int) -> int:
    return int(_llm_float(name, float(default), float(lo), float(hi)))


def _llm_flag(name: str, default: bool) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    if raw in ("1", "true", "yes", "on", "t", "y"):
        return True
    if raw in ("0", "false", "no", "off", "f", "n"):
        return False
    _llm_warn(name, raw, default)
    return default


def _llm_list(name: str, default: tuple) -> tuple:
    raw = os.environ.get(name, "")
    items = tuple(dict.fromkeys(p.strip() for p in raw.split(",") if p.strip()))
    return items or default


def _llm_budgets(name: str) -> dict:
    """``feature:usd,feature:usd`` -> {feature: usd}.  Bad entries are skipped."""
    out: dict = {}
    for part in os.environ.get(name, "").split(","):
        key, _, val = part.partition(":")
        key = key.strip().lower()
        if not key:
            continue
        try:
            usd = float(val)
        except ValueError:
            _llm_warn(f"{name}[{key}]", val, "no budget")
            continue
        if usd >= 0:
            out[key] = usd
    return out


# Defaults (evidence and dates: docs/llm-provider.md).  Bedrock is OFF by default
# (LLM_BEDROCK_ENABLED): on account 208638972407 every model currently fails
# (5.5 models: not available for this account; 4.x models: token quota 0), so
# with the flag off each feature keeps exactly the provider path it had before
# this layer.  When enabled, the 5.5 models are listed first because they are
# cheaper; the circuit breaker skips a model that fails.  Geographic ``us.``
# profiles keep data in US Regions; ``global.`` profiles (any commercial
# Region) are used only with LLM_BEDROCK_GLOBAL_FALLBACK=1.
LLM_DEFAULT_TIER_MODELS = {
    "fast": ("us.anthropic.claude-haiku-5-5", "us.anthropic.claude-haiku-4-5-20251001-v1:0"),
    "standard": ("us.anthropic.claude-sonnet-5-5", "us.anthropic.claude-sonnet-4-6"),
    "deep": ("us.anthropic.claude-opus-5-5", "us.anthropic.claude-sonnet-5-5", "us.anthropic.claude-sonnet-4-6"),
}
# Direct Anthropic API ids: the ones production already uses today (known good),
# (the screener keeps NL_SCREENER_MODEL, default claude-haiku-5-5, which main already called directly).
LLM_DEFAULT_ANTHROPIC_MODELS = {"fast": "claude-haiku-4-5-20251001", "standard": "claude-sonnet-4-6",
                                "deep": "claude-sonnet-5"}


@_dataclass(frozen=True)
class LLMSettings:
    bedrock_enabled: bool = False
    region: str = "us-east-2"
    tier_models: dict = _field(default_factory=lambda: dict(LLM_DEFAULT_TIER_MODELS))
    global_fallback: bool = False
    tier_fallback: bool = True
    anthropic_fallback: bool = True
    anthropic_models: dict = _field(default_factory=lambda: dict(LLM_DEFAULT_ANTHROPIC_MODELS))
    connect_timeout_s: float = 3.0
    read_timeout_s: float = 30.0
    fast_read_timeout_s: float = 8.0
    anthropic_floor: float = 0.4
    deadline_s: float = 45.0
    max_retries: int = 1
    backoff_base_s: float = 0.25
    backoff_max_s: float = 2.0
    breaker_failures: int = 3
    breaker_cooldown_s: float = 60.0
    breaker_not_enabled_s: float = 600.0
    thinking_min_tokens: int = 1024
    prompt_cache: bool = True
    cache_min_chars: int = 4000
    disabled_features: tuple = ()
    feature_budgets_usd: dict = _field(default_factory=dict)
    max_pool_connections: int = 20


def llm_settings() -> LLMSettings:
    """Current LLM provider settings (cheap; read on every call)."""
    tiers = {
        tier: _llm_list(f"LLM_{tier.upper()}_MODELS", models)
        for tier, models in LLM_DEFAULT_TIER_MODELS.items()
    }
    legacy = {"fast": "ANTHROPIC_HAIKU_MODEL", "standard": "ANTHROPIC_SONNET_MODEL"}   # existing env names
    anth = {
        tier: _llm_str(f"LLM_ANTHROPIC_{tier.upper()}_MODEL", _llm_str(legacy.get(tier, "_"), model))
        for tier, model in LLM_DEFAULT_ANTHROPIC_MODELS.items()
    }
    read_timeout = _llm_float("LLM_READ_TIMEOUT_S", 30.0, 1.0, 300.0)
    return LLMSettings(
        bedrock_enabled=_llm_flag("LLM_BEDROCK_ENABLED", False) and not _llm_flag("PREFER_OPENAI", False),
        region=_llm_str("LLM_BEDROCK_REGION", _llm_str("AWS_REGION", "us-east-2")),
        tier_models=tiers,
        global_fallback=_llm_flag("LLM_BEDROCK_GLOBAL_FALLBACK", False),
        tier_fallback=_llm_flag("LLM_TIER_FALLBACK", True),
        anthropic_fallback=_llm_flag("LLM_ANTHROPIC_FALLBACK", True),
        anthropic_models=anth,
        connect_timeout_s=_llm_float("LLM_CONNECT_TIMEOUT_S", 3.0, 0.5, 30.0),
        read_timeout_s=read_timeout,
        fast_read_timeout_s=_llm_float("LLM_FAST_READ_TIMEOUT_S", 8.0, 1.0, 300.0),
        anthropic_floor=_llm_float("LLM_ANTHROPIC_FLOOR", 0.4, 0.0, 0.9),
        deadline_s=_llm_float("LLM_DEADLINE_S", 45.0, 1.0, 600.0),
        max_retries=_llm_int("LLM_MAX_RETRIES", 1, 0, 5),
        backoff_base_s=_llm_float("LLM_BACKOFF_BASE_S", 0.25, 0.0, 10.0),
        backoff_max_s=_llm_float("LLM_BACKOFF_MAX_S", 2.0, 0.0, 30.0),
        breaker_failures=_llm_int("LLM_BREAKER_FAILURES", 3, 1, 100),
        breaker_cooldown_s=_llm_float("LLM_BREAKER_COOLDOWN_S", 60.0, 1.0, 3600.0),
        breaker_not_enabled_s=_llm_float("BEDROCK_BREAKER_TTL_S", 600.0, 10.0, 86400.0),
        thinking_min_tokens=_llm_int("LLM_THINKING_MIN_TOKENS", 1024, 0, 32000),
        prompt_cache=_llm_flag("LLM_PROMPT_CACHE", True),
        cache_min_chars=_llm_int("LLM_CACHE_MIN_CHARS", 4000, 0, 10_000_000),
        disabled_features=tuple(f.lower() for f in _llm_list("LLM_DISABLED_FEATURES", ())),
        feature_budgets_usd=_llm_budgets("LLM_FEATURE_BUDGETS_USD"),
        max_pool_connections=_llm_int("LLM_MAX_POOL_CONNECTIONS", 20, 1, 200),
    )
