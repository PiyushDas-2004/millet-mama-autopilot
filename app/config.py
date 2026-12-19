"""Settings read from environment variables. Secrets never live in code."""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo


def _load_dotenv(path: str = ".env") -> None:
    """Local runs only: read KEY=VALUE lines from .env without overriding real env vars."""
    if not os.path.exists(path):
        return
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())


if os.environ.get("APP_ENV") != "test":
    _load_dotenv()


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

    # gemini (deployed, free tier) | ollama (local development, no quota)
    llm_provider: str = field(default_factory=lambda: _env("LLM_PROVIDER", "gemini").lower())
    gemini_api_key: str = field(default_factory=lambda: _env("GEMINI_API_KEY"))
    ollama_url: str = field(default_factory=lambda: _env("OLLAMA_URL", "http://localhost:11434").rstrip("/"))
    ollama_model: str = field(default_factory=lambda: _env("OLLAMA_MODEL", "gemma4:e4b"))
    llm_model: str = field(default_factory=lambda: _env("LLM_MODEL", "gemini-3.5-flash-lite"))
    llm_fallback_models: list = field(default_factory=lambda: [m.strip() for m in _env(
        "LLM_FALLBACK_MODELS", "gemini-flash-lite-latest,gemini-flash-latest").split(",") if m.strip()])

    telegram_bot_token: str = field(default_factory=lambda: _env("TELEGRAM_BOT_TOKEN"))
    telegram_chat_id: str = field(default_factory=lambda: _env("TELEGRAM_CHAT_ID"))
    telegram_webhook_secret: str = field(default_factory=lambda: _env("TELEGRAM_WEBHOOK_SECRET"))

    discord_bot_token: str = field(default_factory=lambda: _env("DISCORD_BOT_TOKEN"))
    discord_channel_id: str = field(default_factory=lambda: _env("DISCORD_CHANNEL_ID"))

    brevo_api_key: str = field(default_factory=lambda: _env("BREVO_API_KEY"))
    email_from_name: str = field(default_factory=lambda: _env("EMAIL_FROM_NAME", "Millet Mama"))
    email_from_address: str = field(default_factory=lambda: _env("EMAIL_FROM_ADDRESS"))
    # Where failure alerts and "post it yourself" reminders are emailed (optional).
    alert_email: str = field(default_factory=lambda: _env("ALERT_EMAIL"))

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
