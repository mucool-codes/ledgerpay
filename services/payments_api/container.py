"""Wires settings, database, acquirer and services together once, at startup."""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from services.payments_api.acquirer import Acquirer
from services.payments_api.services.idempotency import Idempotency
from services.payments_api.services.merchants import MerchantService
from services.payments_api.services.payments import PaymentService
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


def build_container(
    settings: ApiSettings,
    engine: AsyncEngine,
    factory: async_sessionmaker[AsyncSession],
    acquirer: Acquirer,
) -> Container:
    idem = Idempotency(factory, settings.idempotency_lock_seconds, settings.secrets_key)
    return Container(
        settings=settings,
        engine=engine,
        factory=factory,
        acquirer=acquirer,
        payments=PaymentService(factory, idem, acquirer, settings.max_payment_paise),
        merchants=MerchantService(factory, idem, settings.secrets_key),
        webhooks=WebhookService(factory, idem),
    )
