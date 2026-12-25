"""Settings specific to payments-api, on top of the shared ones in libs/common."""

from __future__ import annotations

from functools import lru_cache

from libs.common.config import Settings


class ApiSettings(Settings):
    # Per HTTP call to the acquirer. A stalled bank must not stall us.
    acquirer_timeout_seconds: float = 3.0
    # Attempts per authorize call; every attempt reuses the same acquirer request id.
    acquirer_attempts: int = 2
    # How long an in-progress idempotency key stays locked if the request dies.
    idempotency_lock_seconds: int = 30
    # Background job that resolves payments left in `created` by an acquirer timeout.
    resolver_enabled: bool = True
    resolver_interval_seconds: float = 5.0
    resolver_min_age_seconds: float = 20.0


@lru_cache
def get_api_settings() -> ApiSettings:
    return ApiSettings()
