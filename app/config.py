"""Application settings, read from environment variables (or a local .env file).

All paths default to locations inside the project. Application storage lives in
DATA_DIR and is separate from the legacy system's database, which we never touch.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

try:  # optional dependency; plain env vars work without it
    from dotenv import load_dotenv

    load_dotenv(ROOT / ".env")
except ImportError:  # pragma: no cover
    pass


def _path(name: str, default: str) -> Path:
    p = Path(os.environ.get(name, default))
    return p if p.is_absolute() else ROOT / p


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    exports_dir: Path
    company_dir: Path
    scenario_date: date
    legacy_ui_url: str
    telegram_api_base: str
    smtp_host: str
    smtp_port: int
    kb_link_base: str = "http://127.0.0.1:8090"  # Phase 4 document server (signed page links)
    # Phase 5: the token is a secret - kept out of repr, logs and model tools
    telegram_bot_token: str = field(default="", repr=False)
    telegram_poll_timeout: int = 25
    dispatch_max_attempts: int = 5
    dispatch_send_timeout: float = 15.0
    # Phase 6: staff web app and review reminders
    app_base_url: str = "http://127.0.0.1:8095"
    review_reminder_minutes: int = 120
    reminder_check_seconds: int = 60
    reminder_from: str = "review-reminders@selatbestari.test"
    smtp_mailbox_url: str = "http://127.0.0.1:8082/mail"   # simulator mailbox, used to reconcile uncertain sends
    count_refresh_seconds: int = 20

    @property
    def db_path(self) -> Path:
        """Main application database (no direct personal identifiers)."""
        return self.data_dir / "app.db"

    @property
    def restricted_db_path(self) -> Path:
        """Restricted store for personal data (party contacts, Telegram mapping)."""
        return self.data_dir / "restricted" / "pii.db"


def load_settings() -> Settings:
    return Settings(
        data_dir=_path("DATA_DIR", "data"),
        exports_dir=_path("EXPORTS_DIR", "exports"),
        company_dir=_path("COMPANY_DIR", "company_files"),
        scenario_date=date.fromisoformat(os.environ.get("SCENARIO_DATE", "2026-11-20")),
        legacy_ui_url=os.environ.get("LEGACY_UI_URL", "http://127.0.0.1:8081"),
        telegram_api_base=os.environ.get("TELEGRAM_API_BASE", "http://127.0.0.1:8082/bot{token}/"),
        smtp_host=os.environ.get("SMTP_HOST", "127.0.0.1"),
        smtp_port=int(os.environ.get("SMTP_PORT", "1026")),
        kb_link_base=os.environ.get("KB_LINK_BASE", "http://127.0.0.1:8090"),
        telegram_bot_token=os.environ.get("TELEGRAM_BOT_TOKEN", ""),
        telegram_poll_timeout=int(os.environ.get("TELEGRAM_POLL_TIMEOUT", "25")),
        dispatch_max_attempts=int(os.environ.get("DISPATCH_MAX_ATTEMPTS", "5")),
        dispatch_send_timeout=float(os.environ.get("DISPATCH_SEND_TIMEOUT", "15")),
        app_base_url=os.environ.get("APP_BASE_URL", "http://127.0.0.1:8095"),
        review_reminder_minutes=int(os.environ.get("REVIEW_REMINDER_MINUTES", "120")),
        reminder_check_seconds=int(os.environ.get("REMINDER_CHECK_SECONDS", "60")),
        reminder_from=os.environ.get("REMINDER_FROM", "review-reminders@selatbestari.test"),
        smtp_mailbox_url=os.environ.get("SMTP_MAILBOX_URL", "http://127.0.0.1:8082/mail"),
        count_refresh_seconds=int(os.environ.get("COUNT_REFRESH_SECONDS", "20")),
    )
