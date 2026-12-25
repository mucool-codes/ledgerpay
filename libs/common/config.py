"""Settings read from environment variables prefixed ``LEDGERPAY_``."""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="LEDGERPAY_", env_file=".env", extra="ignore")

    database_url: str = "postgresql+asyncpg://ledgerpay:ledgerpay@localhost:5432/ledgerpay"
    # Database connections per process. The total over all processes must stay below the server's
    # max_connections; tests/unit/test_connection_budget.py does that sum for production.
    db_pool_size: int = Field(default=10, gt=0)
    redis_url: str = "redis://localhost:6379/0"
    kafka_bootstrap: str = "localhost:9092"
    acquirer_url: str = "http://localhost:8090"
    admin_api_key: str = "dev-admin-key-change-me"
    # Fernet key that encrypts merchant webhook secrets. Empty means "not configured".
    secrets_key: str = ""
    # Largest single payment: Rs 10,00,000 = 100,000,000 paise.
    max_payment_paise: int = Field(default=100_000_000, gt=0)
    log_level: str = "INFO"
    # SSRF guard exception: allow webhook URLs on private addresses. Local Compose only, because
    # the test merchant sits on a private address. Never true in the deployed environment.
    allow_private_webhook_urls: bool = False
    # Traces: "log" writes one JSON line per finished span, "none" turns tracing off.
    trace_export: Literal["none", "log"] = "none"
    trace_sample_ratio: float = Field(default=1.0, ge=0, le=1)
    # Port for /metrics in services that have no HTTP server of their own. 0 = off.
    metrics_port: int = 9100


@lru_cache
def get_settings() -> Settings:
    return Settings()
