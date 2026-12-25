"""FastAPI dependencies: the container, the authenticated merchant, the idempotency key."""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, Header, Request

from libs.common.logging import bind_context, get_logger
from libs.common.telemetry.metrics import RATE_LIMITED
from services.payments_api import auth
from services.payments_api.container import Container
from services.payments_api.errors import ApiError

log = get_logger("payments_api.deps")


def get_container(request: Request) -> Container:
    c: Container = request.app.state.container
    return c


Cont = Annotated[Container, Depends(get_container)]


async def current_merchant(
    c: Cont, authorization: Annotated[str | None, Header()] = None
) -> auth.MerchantContext:
    merchant = await auth.authenticate_merchant(c.factory, authorization, c.auth_cache)
    bind_context(merchant_id=merchant.id)
    await enforce_rate_limit(c, merchant)
    return merchant


async def enforce_rate_limit(c: Container, merchant: auth.MerchantContext) -> None:
    """Take one token from the key's bucket, or raise 429. Fails open if Redis is down."""
    if c.limiter is None:
        return
    s = c.settings
    rps = merchant.rate_limit_rps or s.rate_limit_rps
    burst = merchant.rate_limit_burst or s.rate_limit_burst
    try:
        decision = await c.limiter.take(merchant.key_id, rps, burst)
    except Exception as exc:  # Redis down or slow: a limiter outage must not become an API outage
        log.warning("rate_limiter_unavailable", error=type(exc).__name__)
        return
    if not decision.allowed:
        RATE_LIMITED.inc()
        raise ApiError(
            429,
            "rate_limit_error",
            "rate_limit_exceeded",
            f"Too many requests. Retry after {decision.retry_after_seconds}s.",
            headers={"Retry-After": str(decision.retry_after_seconds)},
        )


async def acquirer_available(c: Cont) -> None:
    """Fail fast with 503 before creating a payment if the acquirer circuit is open."""
    if c.breaker is not None and c.breaker.state == "open":
        wait = max(1, c.breaker.retry_after_seconds())
        raise ApiError(
            503,
            "api_error",
            "acquirer_unavailable",
            f"The payment network is unavailable. Retry after {wait}s.",
            headers={"Retry-After": str(wait)},
        )


async def admin(c: Cont, authorization: Annotated[str | None, Header()] = None) -> None:
    auth.require_admin(authorization, c.settings.admin_api_key)


def idempotency_key(
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
) -> str:
    if not idempotency_key:
        raise ApiError(
            400,
            "invalid_request_error",
            "idempotency_key_required",
            "Send an Idempotency-Key header.",
        )
    if len(idempotency_key) > 255:
        raise ApiError(
            400,
            "invalid_request_error",
            "idempotency_key_too_long",
            "Idempotency-Key is at most 255 characters.",
        )
    return idempotency_key


Merchant = Annotated[auth.MerchantContext, Depends(current_merchant)]
IdemKey = Annotated[str, Depends(idempotency_key)]
Admin = Annotated[None, Depends(admin)]
AcquirerUp = Annotated[None, Depends(acquirer_available)]
