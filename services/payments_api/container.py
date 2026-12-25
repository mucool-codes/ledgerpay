"""Wires settings, database, acquirer and services together once, at startup."""

from __future__ import annotations

from dataclasses import dataclass

from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from services.payments_api.acquirer import Acquirer
from services.payments_api.authcache import AuthCache
from services.payments_api.ratelimit import RateLimiter
from services.payments_api.resilience import CircuitBreaker, GuardedAcquirer
from services.payments_api.services.idempotency import Idempotency
from services.payments_api.services.merchants import MerchantService
from services.payments_api.services.payments import PaymentService
from services.payments_api.services.reports import ReportSender
from services.payments_api.services.webhooks import WebhookService
from services.payments_api.settings import ApiSettings


@dataclass
class Container:
    settings: ApiSettings
    engine: AsyncEngine
    factory: async_sessionmaker[AsyncSession]
    acquirer: Acquirer
    payments: PaymentService
    merchants: MerchantService
    webhooks: WebhookService
    reports: ReportSender
    # Hardening pieces. None means "off": tests that do not need Redis or the breaker leave
    # them out, and a Redis outage at startup still lets the API serve (see main.py).
    redis: Redis | None = None
    limiter: RateLimiter | None = None
    auth_cache: AuthCache | None = None
    breaker: CircuitBreaker | None = None


def build_container(
    settings: ApiSettings,
    engine: AsyncEngine,
    factory: async_sessionmaker[AsyncSession],
    acquirer: Acquirer,
    *,
    redis: Redis | None = None,
    breaker: CircuitBreaker | None = None,
) -> Container:
    if breaker is not None:
        acquirer = GuardedAcquirer(acquirer, breaker)
    auth_cache = AuthCache(redis, settings.auth_cache_ttl_seconds) if redis is not None else None
    idem = Idempotency(factory, settings.idempotency_lock_seconds, settings.secrets_key)
    reports = ReportSender(
        factory, acquirer, settings.report_first_retry_seconds, settings.report_max_retry_seconds
    )
    return Container(
        settings=settings,
        engine=engine,
        factory=factory,
        acquirer=acquirer,
        payments=PaymentService(factory, idem, acquirer, settings.max_payment_paise, reports),
        merchants=MerchantService(
            factory,
            idem,
            settings.secrets_key,
            auth_cache=auth_cache,
            allow_private_urls=settings.allow_private_webhook_urls,
        ),
        webhooks=WebhookService(factory, idem),
        reports=reports,
        redis=redis,
        limiter=RateLimiter(redis) if redis is not None else None,
        auth_cache=auth_cache,
        breaker=breaker,
    )
