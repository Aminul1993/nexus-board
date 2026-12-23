"""Application settings, loaded from environment variables (and an optional .env file)."""

import logging
import os
import secrets
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent
# Values that must never sign a session cookie: they are public in this repo.
PLACEHOLDER_SECRETS = {"", "change-me", "change-me-to-a-long-random-string"}
MIN_SECRET_LENGTH = 32

log = logging.getLogger(__name__)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    app_name: str = "Nexus Board"
    environment: str = "development"
    # The team's time zone: decides when "today" starts for due dates and overdue badges.
    app_timezone: str = "UTC"

    database_url: str = "postgresql+psycopg://nexus:nexus@localhost:5432/nexus_board"

    secret_key: str | None = None
    session_cookie_name: str = "nexus_session"
    session_max_age_seconds: int = 60 * 60 * 12
    session_https_only: bool = False

    groq_api_key: str | None = None
    groq_model: str = "openai/gpt-oss-120b"
    groq_max_attempts: int = 3
    # Hard limit for one whole BRD generation, retries included. Keep your proxy's read
    # timeout above this (see README).
    groq_total_seconds: float = 100.0
    groq_max_completion_tokens: int = 16_384
    brd_max_chars: int = 20_000

    max_upload_mb: int = 10

    login_max_attempts: int = 10  # per client IP + email
    login_max_attempts_per_ip: int = 50  # per client IP, any email (stops password spraying)
    login_window_seconds: int = 15 * 60

    @field_validator("app_timezone")
    @classmethod
    def _known_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError(f"Unknown time zone {value!r}; use an IANA name such as Asia/Dhaka.") from exc
        return value

    @property
    def is_production(self) -> bool:
        return self.environment.lower() == "production"

    @property
    def max_upload_bytes(self) -> int:
        return self.max_upload_mb * 1024 * 1024


def session_secret(config: "Settings") -> str:
    """The key that signs session cookies.

    A missing, placeholder or short SECRET_KEY stops a production start. Elsewhere it is
    replaced by a random key, so cookies cannot be forged (sessions just end on restart).
    """
    key = config.secret_key or ""
    if key not in PLACEHOLDER_SECRETS and len(key) >= MIN_SECRET_LENGTH:
        return key
    if config.is_production:
        raise RuntimeError(
            f"Set SECRET_KEY to a random string of at least {MIN_SECRET_LENGTH} characters in production."
        )
    log.warning("SECRET_KEY is missing or weak; using a random key. Sessions end when the app restarts.")
    return secrets.token_urlsafe(MIN_SECRET_LENGTH)


@lru_cache
def get_settings() -> Settings:
    # NEXUS_ENV_FILE picks the settings file; empty disables it (the test suite does this so a
    # developer's own .env cannot change test results).
    return Settings(_env_file=os.environ.get("NEXUS_ENV_FILE", ".env") or None)


settings = get_settings()
