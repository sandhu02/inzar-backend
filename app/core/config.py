from typing import Literal, Self
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from pydantic import AliasChoices, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# libpq query parameters that Neon puts in its connection strings. asyncpg
# rejects them as unknown keyword arguments; TLS is passed as connect_args.
_LIBPQ_ONLY_PARAMS = {"sslmode", "channel_binding"}
_TLS_SSLMODES = {"require", "verify-ca", "verify-full"}


def normalize_database_url(url: str) -> tuple[str, bool]:
    """Turn a libpq-style URL (as Neon issues them) into an asyncpg URL.

    Returns the URL and whether its ``sslmode`` asked for TLS.
    """
    parts = urlsplit(url)
    scheme = "postgresql+asyncpg" if parts.scheme in ("postgres", "postgresql") else parts.scheme
    query = parse_qsl(parts.query, keep_blank_values=True)
    wants_tls = any(key == "sslmode" and value in _TLS_SSLMODES for key, value in query)
    kept = [(key, value) for key, value in query if key not in _LIBPQ_ONLY_PARAMS]
    normalized = urlunsplit((scheme, parts.netloc, parts.path, urlencode(kept), parts.fragment))
    return normalized, wants_tls


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Environment & Logging
    APP_ENV: Literal["development", "test", "production"] = "development"
    LOG_LEVEL: str = "INFO"
    SECRET_KEY: str = Field(
        default="development_secret_key_at_least_32_characters_long_min_len",
        min_length=32,
    )

    # Database. Neon's own URLs (postgresql://...?sslmode=require) are accepted
    # as-is: they are converted to asyncpg URLs and turn DATABASE_SSL on.
    DATABASE_URL: str = "postgresql+asyncpg://postgres:postgres@localhost:5432/inzar"
    # Direct (non-pooled) URL for migrations. `neon env pull` names it
    # DATABASE_URL_UNPOOLED; DATABASE_URL_DIRECT wins when both are set.
    DATABASE_URL_DIRECT: str = Field(
        default="postgresql+asyncpg://postgres:postgres@localhost:5432/inzar",
        validation_alias=AliasChoices("DATABASE_URL_DIRECT", "DATABASE_URL_UNPOOLED"),
    )
    TEST_DATABASE_URL: str = "postgresql+asyncpg://postgres:postgres@localhost:5432/inzar_test"
    DATABASE_SSL: bool = False

    # Authentication & Tokens
    ACCESS_TOKEN_TTL_MINUTES: int = 15
    REFRESH_TOKEN_TTL_DAYS: int = 30
    GOOGLE_CLIENT_IDS: list[str] | str = Field(default_factory=list)

    # One-time email codes (verification & password reset)
    EMAIL_CODE_TTL_MINUTES: int = Field(default=15, ge=1)
    EMAIL_CODE_MAX_ATTEMPTS: int = Field(default=5, ge=1)
    EMAIL_CODE_RESEND_COOLDOWN_SECONDS: int = Field(default=60, ge=0)
    EMAIL_CODE_MAX_SENDS_PER_HOUR: int = Field(default=5, ge=1)

    # CORS
    CORS_ORIGINS: list[str] | str = Field(
        default_factory=lambda: ["http://localhost:3000", "http://localhost:5173"]
    )

    # Cloudinary
    CLOUDINARY_CLOUD_NAME: str = "demo"
    CLOUDINARY_API_KEY: str = "123456789012345"
    CLOUDINARY_API_SECRET: str = "abcdefghijklmnopqrstuvwxyz12"
    CLOUDINARY_UPLOAD_FOLDER: str = "inzar/incidents"

    # Email
    EMAIL_PROVIDER: Literal["console", "resend", "smtp"] = "console"
    RESEND_API_KEY: str = ""
    EMAIL_FROM: str = "Inzar Alerts <alerts@inzar.app>"
    SMTP_HOST: str = "smtp.gmail.com"
    SMTP_PORT: int = 587  # 587 = STARTTLS, 465 = implicit TLS
    SMTP_USERNAME: str = ""
    SMTP_PASSWORD: str = ""
    SMTP_TIMEOUT_SECONDS: float = 15.0

    # Push Notifications
    PUSH_PROVIDER: Literal["log", "fcm"] = "log"
    # Empty: use the project_id from the service account key.
    FCM_PROJECT_ID: str = ""
    # The service account key's JSON, or a path to the key file.
    FCM_SERVICE_ACCOUNT_JSON: str = ""

    # Review Pipeline
    # stub: approve unless the category or review_mode requires a moderator.
    # claude: Claude looks at the photo and description (needs ANTHROPIC_API_KEY).
    REVIEW_PROVIDER: Literal["stub", "claude"] = "stub"
    ANTHROPIC_API_KEY: str = ""
    REVIEW_MODEL: str = "claude-opus-5-5"
    REVIEW_EFFORT: Literal["low", "medium", "high"] = "medium"
    REVIEW_TIMEOUT_SECONDS: float = Field(default=60.0, gt=0)

    # Background worker
    # How often the worker queues a lifecycle sweep (stale / expired reports).
    LIFECYCLE_SWEEP_INTERVAL_SECONDS: int = Field(default=300, ge=30)
    # Seed default categories and settings when the API starts (idempotent).
    SEED_ON_STARTUP: bool = True

    # Rate Limiting
    RATE_LIMIT_ENABLED: bool = True
    RATE_LIMIT_AUTH_PER_MINUTE: int = 10
    RATE_LIMIT_SUBMISSION_PER_HOUR: int = 30
    RATE_LIMIT_SIGNING_PER_MINUTE: int = 15
    RATE_LIMIT_FLAG_PER_MINUTE: int = 20

    # Optional Monitoring
    SENTRY_DSN: str | None = None

    @field_validator("CORS_ORIGINS", mode="before")
    @classmethod
    def parse_cors_origins(cls, v: object) -> list[str]:
        if isinstance(v, str):
            return [origin.strip() for origin in v.split(",") if origin.strip()]
        if isinstance(v, list):
            return [str(origin).strip() for origin in v if str(origin).strip()]
        return ["*"]

    @field_validator("GOOGLE_CLIENT_IDS", mode="before")
    @classmethod
    def parse_google_client_ids(cls, v: object) -> list[str]:
        if isinstance(v, str):
            return [client_id.strip() for client_id in v.split(",") if client_id.strip()]
        if isinstance(v, list):
            return [str(item).strip() for item in v if str(item).strip()]
        return []

    @model_validator(mode="after")
    def normalize_database_urls(self) -> Self:
        wants_tls = False
        for field in ("DATABASE_URL", "DATABASE_URL_DIRECT", "TEST_DATABASE_URL"):
            url, tls = normalize_database_url(getattr(self, field))
            setattr(self, field, url)
            wants_tls = wants_tls or tls
        if wants_tls:
            self.DATABASE_SSL = True
        return self


settings = Settings()
