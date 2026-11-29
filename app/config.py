import os
import secrets
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
load_dotenv(ROOT / ".env")


def _sqlite_database_path(database_url: str) -> Path:
    if not database_url.startswith("sqlite:///"):
        raise ValueError(
            "RISKLENS_DATABASE_URL currently supports SQLite URLs only. "
            "A PostgreSQL URL requires a database adapter; use SQLite on a persistent mounted volume."
        )
    path = database_url.removeprefix("sqlite:///")
    if not path:
        raise ValueError("RISKLENS_DATABASE_URL must include a SQLite database path.")
    return Path(path)


_DATABASE_URL = os.getenv("RISKLENS_DATABASE_URL", "sqlite:///./data/risklens.sqlite3")


def _positive_int_env(name: str, default: str) -> int:
    value = int(os.getenv(name, default))
    if value < 1:
        raise ValueError(f"{name} must be a positive integer")
    return value


class Settings:
    database_path: Path = _sqlite_database_path(_DATABASE_URL)
    model_path: Path = Path(os.getenv("RISKLENS_MODEL_PATH", str(ROOT / "artifacts/risk_model.joblib")))
    model_sha256: str | None = os.getenv("RISKLENS_MODEL_SHA256") or None
    demo_seed: int = int(os.getenv("RISKLENS_DEMO_SEED", "41"))
    rate_limit_per_minute: int = int(os.getenv("RISKLENS_RATE_LIMIT_PER_MINUTE", "120"))
    trusted_proxy_cidrs: tuple[str, ...] = tuple(item.strip() for item in os.getenv("RISKLENS_TRUSTED_PROXY_CIDRS", "").split(",") if item.strip())
    request_observation_retention_days: int = _positive_int_env("RISKLENS_REQUEST_RETENTION_DAYS", "30")
    audit_retention_days: int = _positive_int_env("RISKLENS_AUDIT_RETENTION_DAYS", "365")
    razorpay_event_retention_days: int = _positive_int_env("RISKLENS_RAZORPAY_EVENT_RETENTION_DAYS", "365")
    razorpay_snapshot_retention_days: int = _positive_int_env("RISKLENS_RAZORPAY_SNAPSHOT_RETENTION_DAYS", "365")
    llm_base_url: str | None = os.getenv("RISKLENS_LLM_BASE_URL") or None
    llm_api_key: str | None = os.getenv("RISKLENS_LLM_API_KEY") or None
    llm_model: str | None = os.getenv("RISKLENS_LLM_MODEL") or None
    allow_synthetic_llm: bool = os.getenv("RISKLENS_ALLOW_SYNTHETIC_LLM", "false").lower() == "true"
    session_isolation: bool = os.getenv("RISKLENS_SESSION_ISOLATION", "true").lower() == "true"
    session_secret: str = os.getenv("RISKLENS_SESSION_SECRET", "") or secrets.token_urlsafe(48)
    session_cookie_secure: bool = os.getenv("RISKLENS_SESSION_COOKIE_SECURE", "false").lower() == "true"
    max_demo_sessions: int = max(1, int(os.getenv("RISKLENS_MAX_DEMO_SESSIONS", "500")))
    razorpay_mode: str = os.getenv("RISKLENS_RAZORPAY_MODE", "disabled").lower()
    razorpay_test_webhook_secret: str | None = os.getenv("RISKLENS_RAZORPAY_TEST_WEBHOOK_SECRET") or None
    razorpay_test_read_token: str | None = os.getenv("RISKLENS_RAZORPAY_TEST_READ_TOKEN") or None


@lru_cache
def get_settings() -> Settings:
    return Settings()
