"""Settings specific to payments-api, on top of the shared ones in libs/common."""

from __future__ import annotations

from functools import lru_cache

from pydantic import Field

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
    # Background job that sends the bank any capture, refund or void it has not heard about.
    # First retry after this long, doubling up to the maximum. Keep the first one longer than
    # acquirer_timeout_seconds * acquirer_attempts, so a call still in flight is not repeated.
    reports_enabled: bool = True
    report_interval_seconds: float = 5.0
    report_first_retry_seconds: float = 15.0
    report_max_retry_seconds: float = 60.0
    # Requests worked on at once in one process; more than this get 503 with Retry-After. The rate
    # limit protects us from one merchant, this from all of them together.
    max_requests_in_flight: int = Field(default=100, gt=0)
    # Rate limit when a merchant has no override of its own: tokens per second and bucket size.
    rate_limit_rps: int = 100
    rate_limit_burst: int = 200
    # Merchant and API-key lookups are cached in Redis this long. Revoking deletes the entry.
    auth_cache_ttl_seconds: int = 60
    # A dead Redis must not stall requests: every Redis call gives up after this long.
    redis_timeout_seconds: float = 0.25
    # Acquirer circuit breaker: open after this share of failures in the last N calls.
    breaker_window: int = 20
    breaker_failure_ratio: float = 0.5
    breaker_open_seconds: float = 30.0


@lru_cache
def get_api_settings() -> ApiSettings:
    return ApiSettings()
