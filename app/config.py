"""Settings read from environment variables. Secrets never live in code."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


@dataclass
class Settings:
    database_url: str = field(default_factory=lambda: _env("DATABASE_URL"))
    app_password: str = field(default_factory=lambda: _env("APP_PASSWORD"))
    session_secret: str = field(default_factory=lambda: _env("SESSION_SECRET", "dev-only-secret"))
    tick_secret: str = field(default_factory=lambda: _env("TICK_SECRET"))
    public_base_url: str = field(default_factory=lambda: _env("PUBLIC_BASE_URL", "http://localhost:8000").rstrip("/"))
    display_tz_name: str = field(default_factory=lambda: _env("DISPLAY_TZ", "Asia/Kolkata"))

    anthropic_api_key: str = field(default_factory=lambda: _env("ANTHROPIC_API_KEY"))
    llm_model: str = field(default_factory=lambda: _env("LLM_MODEL", "claude-opus-5-5"))

    telegram_bot_token: str = field(default_factory=lambda: _env("TELEGRAM_BOT_TOKEN"))
    telegram_chat_id: str = field(default_factory=lambda: _env("TELEGRAM_CHAT_ID"))
    telegram_webhook_secret: str = field(default_factory=lambda: _env("TELEGRAM_WEBHOOK_SECRET"))

    discord_bot_token: str = field(default_factory=lambda: _env("DISCORD_BOT_TOKEN"))
    discord_channel_id: str = field(default_factory=lambda: _env("DISCORD_CHANNEL_ID"))

    resend_api_key: str = field(default_factory=lambda: _env("RESEND_API_KEY"))
    email_from: str = field(default_factory=lambda: _env("EMAIL_FROM"))  # e.g. Millet Mama <hello@news.example.dpdns.org>
    resend_webhook_secret: str = field(default_factory=lambda: _env("RESEND_WEBHOOK_SECRET"))

    # Delivery policy
    max_attempts: int = 5
    late_grace_minutes: int = 30          # a send this late is held, not fired
    lease_seconds: int = 120              # how long a claimed delivery is "ours"
    discord_nonce_window_seconds: int = 120  # safe re-send window for enforce_nonce

    @property
    def display_tz(self) -> ZoneInfo:
        return ZoneInfo(self.display_tz_name)

    @property
    def sqlalchemy_url(self) -> str:
        url = self.database_url or "sqlite:///./local.db"
        # Neon/Render hand out postgres:// or postgresql:// URLs; use psycopg 3.
        if url.startswith("postgres://"):
            url = "postgresql+psycopg://" + url[len("postgres://"):]
        elif url.startswith("postgresql://"):
            url = "postgresql+psycopg://" + url[len("postgresql://"):]
        return url


settings = Settings()


def reload_settings() -> Settings:
    """Re-read env vars (used by tests)."""
    global settings
    settings = Settings()
    return settings
