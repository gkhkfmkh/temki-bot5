from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()


@dataclass(frozen=True)
class Settings:
    app_secret: str = os.getenv("APP_SECRET", "")
    admin_api_token: str = os.getenv("ADMIN_API_TOKEN", "")
    site_url: str = os.getenv("SITE_URL", "http://127.0.0.1:8000").rstrip("/")
    cookie_secure: bool = os.getenv("COOKIE_SECURE", "false").lower() in {"1", "true", "yes"}
    database_path: str = os.getenv("DATABASE_PATH", "./data/service.sqlite3")
    tg_bot_token: str = os.getenv("TG_BOT_TOKEN", "")
    admin_tg_ids: tuple[int, ...] = tuple(
        int(x.strip()) for x in os.getenv("ADMIN_TG_IDS", "").split(",") if x.strip().isdigit()
    )
    ai_base_url: str = os.getenv("AI_BASE_URL", "").rstrip("/")
    ai_api_key: str = os.getenv("AI_API_KEY", "")
    ai_model: str = os.getenv("AI_MODEL", "")
    ai_system_prompt: str = os.getenv(
        "AI_SYSTEM_PROMPT", "You are a helpful assistant. Answer clearly and accurately."
    )
    ai_max_output_tokens: int = max(64, min(4000, int(os.getenv("AI_MAX_OUTPUT_TOKENS", "800"))))
    max_message_chars: int = max(100, min(12000, int(os.getenv("MAX_MESSAGE_CHARS", "4000"))))
    max_requests_per_minute: int = max(1, min(60, int(os.getenv("MAX_REQUESTS_PER_MINUTE", "12"))))


settings = Settings()


def validate_startup() -> None:
    if len(settings.app_secret) < 32:
        raise RuntimeError("APP_SECRET must contain at least 32 characters")
    if len(settings.admin_api_token) < 24:
        raise RuntimeError("ADMIN_API_TOKEN must contain at least 24 characters")
    db_path = Path(settings.database_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
