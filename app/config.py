"""Runtime configuration loaded dynamically from environment variables."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path

from dotenv import load_dotenv

_ENV_FILE = Path(__file__).resolve().parent.parent / ".env"
load_dotenv(_ENV_FILE, override=False)


def _parse_bool(value: str | None, default: bool) -> bool:
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _parse_float(value: str | None, default: float) -> float:
    if value is None or not value.strip():
        return default
    return float(value)


def _parse_int(value: str | None, default: int) -> int:
    if value is None or not value.strip():
        return default
    return int(value)


def _normalize_database_url(raw_url: str) -> str:
    url = raw_url.strip()
    if url.startswith("postgres://"):
        return "postgresql+psycopg://" + url[len("postgres://") :]
    if url.startswith("postgresql://"):
        return "postgresql+psycopg://" + url[len("postgresql://") :]
    return url


@dataclass(frozen=True)
class Settings:
    database_url: str
    run_embedded_worker: bool
    worker_api_key: str
    worker_poll_seconds: float
    max_history_per_check: int
    allow_private_urls: bool
    api_base_url: str
    database_url_unpooled: str | None = None


def get_settings() -> Settings:
    """Read current environment settings on each call."""
    raw_db_url = os.getenv("DATABASE_URL") or "sqlite:///./healthcheck.db"
    raw_unpooled = os.getenv("DATABASE_URL_UNPOOLED")
    database_url_unpooled = (
        _normalize_database_url(raw_unpooled)
        if raw_unpooled and raw_unpooled.strip()
        else None
    )
    return Settings(
        database_url=_normalize_database_url(raw_db_url),
        run_embedded_worker=_parse_bool(os.getenv("RUN_EMBEDDED_WORKER"), True),
        worker_api_key=os.getenv("WORKER_API_KEY") or "dev-worker-key",
        worker_poll_seconds=_parse_float(os.getenv("WORKER_POLL_SECONDS"), 5.0),
        max_history_per_check=_parse_int(os.getenv("MAX_HISTORY_PER_CHECK"), 50),
        allow_private_urls=_parse_bool(os.getenv("ALLOW_PRIVATE_URLS"), False),
        api_base_url=(os.getenv("API_BASE_URL") or "http://127.0.0.1:8000").rstrip("/"),
        database_url_unpooled=database_url_unpooled,
    )
