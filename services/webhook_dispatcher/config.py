from __future__ import annotations

from functools import lru_cache

from pydantic import Field

from libs.common.config import Settings
from services.webhook_dispatcher.backoff import DEFAULT_DELAYS, MAX_ATTEMPTS


class DispatcherSettings(Settings):
    webhook_timeout_seconds: float = 5.0
    webhook_max_attempts: int = Field(default=MAX_ATTEMPTS, ge=1)
    # Comma-separated seconds. Tests and demos shorten it; production keeps the default.
    webhook_retry_delays: str = ",".join(str(int(d)) for d in DEFAULT_DELAYS)
    webhook_consumer_group: str = "webhook-dispatcher"

    @property
    def retry_delays(self) -> tuple[float, ...]:
        return tuple(float(x) for x in self.webhook_retry_delays.split(",") if x.strip())


@lru_cache
def get_dispatcher_settings() -> DispatcherSettings:
    return DispatcherSettings()
