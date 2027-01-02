"""Application configuration loaded from environment variables."""
from functools import lru_cache
from typing import Dict, List
from urllib.parse import urlparse
import os
import re

from dotenv import dotenv_values

from pydantic import AliasChoices, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


# Secrets that must never be used in production. A SESSION_SECRET that is one
# of these (or too short) is treated as "not set".
_WEAK_SECRETS = {
    "",
    "change-me-in-production",
    "changeme",
    "secret",
    "dev",
    "test",
}
_MIN_SECRET_LEN = 16


def _env(key: str, default):
    """Environment variable, falling back to .env, then ``default``."""
    raw = os.environ.get(key)
    if raw is None:
        raw = _dotenv_values().get(key)
    return default if raw is None else raw


@lru_cache
def _dotenv_values() -> Dict[str, str]:
    """Raw .env entries (pydantic ignores keys that aren't declared fields)."""
    merged: Dict[str, str] = {}
    for name in (".env", ".ENV"):
        merged.update({k: v for k, v in dotenv_values(name).items() if v is not None})
    return merged


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(".env", ".ENV"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # Database (Supabase Postgres). AliasChoices lets a single field accept
    # several env var names so existing .env files keep working.
    database_url: str = Field(
        default="postgresql+asyncpg://postgres:postgres@localhost:5432/waiter",
        validation_alias=AliasChoices("DATABASE_URL", "database_url"),
    )
    # Keep persistent connections to the Supabase pooler (default). Opening a
    # fresh TLS connection per request costs ~1-4 s. Set DB_NULLPOOL=true to
    # go back to one new connection per request.
    db_nullpool: bool = Field(default=False, validation_alias="DB_NULLPOOL")

    # OpenAI / LLM
    openai_api_key: str = Field(default="", validation_alias="OPENAI_API_KEY")
    embedding_model: str = Field(
        default="text-embedding-3-small",
        validation_alias=AliasChoices("EMBEDDING_MODEL", "OPENAI_EMBEDDING_MODEL"),
    )
    embedding_dim: int = Field(default=1536, validation_alias="EMBEDDING_DIM")
    chat_model: str = Field(
        default="gpt-4o-mini",
        validation_alias=AliasChoices("CHAT_MODEL", "OPENAI_CHAT_MODEL"),
    )
    # Kitchen voice input (Phase 1: speech-to-text only).
    transcribe_model: str = Field(
        default="gpt-transcribe", validation_alias="OPENAI_TRANSCRIBE_MODEL"
    )
    transcribe_timeout_s: float = Field(
        default=10.0, validation_alias="OPENAI_TRANSCRIBE_TIMEOUT"
    )
    # Kitchen voice commands (Phase 2: interpretation only, nothing executed).
    # Optional JSON file merged over app/services/voice_lexicon.json.
    voice_lexicon_path: str = Field(default="", validation_alias="VOICE_LEXICON_PATH")
    # Let the chat model pick the dish when the rules can't. Off by default.
    voice_ai_fallback: bool = Field(default=False, validation_alias="VOICE_AI_FALLBACK")

    # App
    app_name: str = "DineOS"
    restaurant_name: str = "Demo Bistro"
    staff_count: int = Field(default=0, ge=0, validation_alias="STAFF_COUNT")
    currency: str = "$"

    # Tax is applied separately to the food, beverage and alcohol parts of a
    # bill. TAX_STATE picks the state prefix; rates are read from env vars
    # named <STATE>_<KIND> in percent, e.g. MH_FOOD=5, MH_BEVERAGE=18,
    # MH_ALCOHOL=<rate>. (Temporary: to be replaced by tax tables.)
    tax_state: str = Field(default="MH", validation_alias="TAX_STATE")

    # Deployment environment. "production" turns on fail-fast security checks:
    # a weak/default SESSION_SECRET or a blank/weak STAFF_TOKEN will refuse to
    # boot. Any value other than production/prod is treated as dev/demo and
    # keeps the permissive out-of-the-box behaviour.
    app_env: str = Field(
        default="development",
        validation_alias=AliasChoices("APP_ENV", "ENV", "ENVIRONMENT"),
    )

    # UPI payment (display QR). Global defaults; per-tenant values in the
    # restaurants table override these. upi_currency is almost always INR.
    upi_vpa: str = Field(default="", validation_alias="UPI_VPA")
    upi_payee_name: str = Field(
        default="", validation_alias="UPI_PAYEE_NAME"
    )
    upi_currency: str = Field(default="INR", validation_alias="UPI_CURRENCY")
    cors_origins: str = Field(
        default="*",
        validation_alias=AliasChoices("CORS_ORIGINS", "ALLOWED_ORIGINS"),
    )
    session_secret: str = Field(
        default="change-me-in-production", validation_alias="SESSION_SECRET"
    )
    # Local testing only: return the password-reset token in the API response.
    password_reset_expose_token: bool = Field(default=False, validation_alias="PASSWORD_RESET_EXPOSE_TOKEN")
    # Legacy shared token retained only for backward compatibility. New admin
    # access uses per-user JWTs and never accepts this value in a URL.
    staff_token: str = Field(default="", validation_alias="STAFF_TOKEN")
    auth_jwt_secret: str = Field(default="change-me-auth-in-production", validation_alias="AUTH_JWT_SECRET")
    auth_cookie_name: str = Field(default="dineos_access", validation_alias="AUTH_COOKIE_NAME")
    auth_token_ttl_seconds: int = Field(default=3600, ge=300, le=86400, validation_alias="AUTH_TOKEN_TTL_SECONDS")
    # Tenant subscriptions. SUBSCRIPTION_TRIAL_DAYS=0 means a new tenant starts with
    # NO plan and must choose one; set it above 0 to give a free trial instead.
    # Dates are compared as calendar days in
    # SUBSCRIPTION_TIMEZONE (an IANA name; falls back to UTC if unavailable).
    subscription_trial_days: int = Field(default=0, ge=0, le=365, validation_alias="SUBSCRIPTION_TRIAL_DAYS")
    subscription_grace_days: int = Field(default=3, ge=0, le=60, validation_alias="SUBSCRIPTION_GRACE_DAYS")
    subscription_timezone: str = Field(default="UTC", validation_alias="SUBSCRIPTION_TIMEZONE")
    # Shared secret for platform-operator endpoints (/platform/*). Empty = disabled.
    subscription_admin_key: str = Field(default="", validation_alias="SUBSCRIPTION_ADMIN_KEY")
    # An EXPIRED tenant's admin may sign in so they can pay; every staff API and
    # page except the subscription pages stays blocked. Managers/kitchen cannot.
    subscription_admin_login_when_expired: bool = Field(default=True, validation_alias="SUBSCRIPTION_ADMIN_LOGIN_WHEN_EXPIRED")
    # Razorpay (test keys are rzp_test_*). The webhook secret is the one you
    # type into Razorpay Dashboard > Webhooks; it is NOT the API key secret.
    razorpay_key_id: str = Field(default="", validation_alias="RAZORPAY_KEY_ID")
    razorpay_key_secret: str = Field(default="", validation_alias="RAZORPAY_KEY_SECRET")
    razorpay_webhook_secret: str = Field(default="", validation_alias="RAZORPAY_WEBHOOK_SECRET")
    supabase_url: str = Field(default="", validation_alias="SUPABASE_URL")
    supabase_anon_key: str = Field(default="", validation_alias="SUPABASE_ANON_KEY")
    supabase_jwt_secret: str = Field(default="", validation_alias="SUPABASE_JWT_SECRET")

    # Sliding inactivity window for customer sessions. Kept short in production
    # to shrink the replay window for a captured token. Overridable via env.
    session_ttl_seconds: int = Field(
        default=30 * 60, validation_alias="SESSION_TTL_SECONDS"
    )

    # Runtime / deployment
    # Startup runs the versioned migration runner by default. Set
    # DB_AUTO_MIGRATE=false when migrations are managed by a separate
    # deployment job instead.
    db_auto_migrate: bool = Field(default=True, validation_alias="DB_AUTO_MIGRATE")
    db_startup_check: bool = Field(default=True, validation_alias="DB_STARTUP_CHECK")
    # auto: Supabase Realtime when configured, otherwise local PostgreSQL
    # LISTEN/NOTIFY. Explicit modes: postgres, supabase, poll.
    realtime_mode: str = Field(default="auto", validation_alias="REALTIME_MODE")
    # Secure cookies are on by default in production; set false only for an
    # explicitly HTTP-only intranet deployment.
    auth_cookie_secure: bool = Field(
        default=True, validation_alias="AUTH_COOKIE_SECURE"
    )
    # Offline deployments should leave this false. UPI display QR remains
    # available without any external gateway.
    online_payments_enabled: bool = Field(
        default=False, validation_alias="ONLINE_PAYMENTS_ENABLED"
    )
    log_level: str = Field(default="INFO", validation_alias="LOG_LEVEL")
    log_json: bool = Field(default=False, validation_alias="LOG_JSON")
    # Timezone for room-bill day boundaries. Offline deployments should keep
    # this explicit rather than relying on the server's system timezone.
    room_bill_timezone: str = Field(
        default="Asia/Kolkata", validation_alias="ROOM_BILL_TIMEZONE"
    )
    # Hour (local time) when a new business day starts for the manager screen,
    # sales reports and order numbers. Invoices and GST use the calendar date.
    business_day_cutoff_hour: int = Field(
        default=4, ge=0, le=12, validation_alias="BUSINESS_DAY_CUTOFF_HOUR"
    )

    # Retrieval / chunking
    top_k: int = Field(
        default=5, validation_alias=AliasChoices("TOP_K", "RETRIEVAL_TOP_K")
    )
    chunk_size: int = Field(default=800, validation_alias="CHUNK_SIZE")
    chunk_overlap: int = Field(default=120, validation_alias="CHUNK_OVERLAP")

    @field_validator("realtime_mode")
    @classmethod
    def _validate_realtime_mode(cls, v: str) -> str:
        mode = (v or "auto").strip().lower()
        if mode not in {"auto", "postgres", "supabase", "poll"}:
            raise ValueError("REALTIME_MODE must be auto, postgres, supabase or poll")
        return mode

    @field_validator("log_level")
    @classmethod
    def _validate_log_level(cls, v: str) -> str:
        level = (v or "INFO").strip().upper()
        if level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
            raise ValueError("LOG_LEVEL must be DEBUG, INFO, WARNING, ERROR or CRITICAL")
        return level

    @field_validator("database_url")
    @classmethod
    def _normalize_db_url(cls, v: str) -> str:
        # Supabase/Render/Heroku give postgres:// — normalize to async driver.
        if v.startswith("postgres://"):
            v = v.replace("postgres://", "postgresql+asyncpg://", 1)
        elif v.startswith("postgresql://"):
            v = v.replace("postgresql://", "postgresql+asyncpg://", 1)
        return v

    def tax_rate(self, kind: str) -> float:
        """Tax rate as a fraction for ``kind`` (food/beverage/alcohol).

        Returns 0 when ``TAX_EXEMPT`` is true or ``kind`` is listed in
        ``TAX_EXEMPT_KINDS`` (comma separated). Otherwise reads
        ``<TAX_STATE>_<KIND>`` (percent) from the environment or .env.
        Unset or invalid values fall back to: food 5%, beverage 18%, and
        alcohol = the beverage rate.
        """
        if _env("TAX_EXEMPT", "").strip().lower() in ("1", "true", "yes", "on"):
            return 0.0
        exempt_kinds = {
            k.strip().lower()
            for k in _env("TAX_EXEMPT_KINDS", "").split(",")
            if k.strip()
        }
        if kind.lower() in exempt_kinds:
            return 0.0
        key = f"{self.tax_state.strip().upper()}_{kind.upper()}"
        raw = _env(key, None)
        if raw is not None and str(raw).strip() != "":
            try:
                pct = float(str(raw).strip().rstrip("%"))
                if 0 <= pct <= 100:
                    return pct / 100
            except ValueError:
                pass
        if kind == "alcohol":
            return self.tax_rate("beverage")
        return {"food": 0.05, "beverage": 0.18}.get(kind, 0.0)

    @property
    def is_production(self) -> bool:
        return self.app_env.strip().lower() in ("production", "prod")

    @staticmethod
    def _is_weak_secret(value: str) -> bool:
        v = (value or "").strip()
        return v.lower() in _WEAK_SECRETS or len(v) < _MIN_SECRET_LEN

    @model_validator(mode="after")
    def _enforce_production_secrets(self) -> "Settings":
        """Fail fast when deployed to production without strong secrets.

        In production:
          - SESSION_SECRET must be set to a strong, non-default value so
            session-token signatures cannot be forged.
          - AUTH_JWT_SECRET must be set to a strong, non-default value so
            logged-in user authentication tokens cannot be forged.
        Outside production these are warnings only, preserving the zero-config
        demo experience.
        """
        if not self.is_production:
            return self
        problems: List[str] = []
        if self._is_weak_secret(self.session_secret):
            problems.append(
                "SESSION_SECRET is unset, default, or too short "
                f"(need >= {_MIN_SECRET_LEN} chars)"
            )
        if self._is_weak_secret(self.auth_jwt_secret):
            problems.append(
                "AUTH_JWT_SECRET is unset, weak, or too short "
                f"(need >= {_MIN_SECRET_LEN} chars)"
            )
        if self.cors_origin_list == ["*"]:
            problems.append(
                "CORS_ORIGINS must list explicit trusted origins; '*' is not "
                "valid for a credentialed production deployment"
            )
        if problems:
            raise ValueError(
                "Refusing to start in production (APP_ENV="
                f"{self.app_env!r}) due to insecure configuration: "
                + "; ".join(problems)
                + ". Set strong values and restart."
            )
        return self

    @property
    def cors_origin_list(self) -> List[str]:
        if self.cors_origins.strip() == "*":
            return ["*"]
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def llm_enabled(self) -> bool:
        return bool(self.openai_api_key)

    @property
    def is_supabase_pooler(self) -> bool:
        """Supabase transaction pooler runs on 6543 and the pooler host.

        It does not support prepared statements, which asyncpg uses by
        default. We detect it so the engine can disable statement caching.
        """
        # Session mode on the same host (port 5432) DOES support prepared
        # statements, so only the transaction-mode port counts here.
        return ":6543" in self.database_url

    @property
    def is_supabase_session_pooler(self) -> bool:
        """Supabase session pooler: same host, port 5432. Prepared statements
        work, but each client connection holds a server slot, so the app's
        own pool is kept small."""
        return "pooler.supabase.com" in self.database_url and not self.is_supabase_pooler

    @property
    def db_requires_ssl(self) -> bool:
        return "supabase" in self.database_url

    @property
    def resolved_supabase_url(self) -> str:
        """Return the HTTPS project URL, deriving it from DATABASE_URL when possible."""
        if self.supabase_url.strip().lower().startswith("http"):
            return self.supabase_url.strip().rstrip("/")
        host = urlparse(self.database_url).hostname or ""
        match = re.search(r"(?:postgres|db)\.([a-z0-9]+)(?:\.pooler)?\.supabase\.co", host, re.I)
        return f"https://{match.group(1)}.supabase.co" if match else ""



@lru_cache
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
