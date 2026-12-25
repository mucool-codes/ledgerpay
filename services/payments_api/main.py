"""FastAPI app factory. Run with: uvicorn services.payments_api.main:create_default_app --factory"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

from fastapi import FastAPI, Request, Response

from libs.common.db import make_engine, make_session_factory
from libs.common.ids import new_ulid
from libs.common.logging import bind_context, configure_logging, get_logger
from libs.common.telemetry import samplers
from libs.common.telemetry.db import trace_engine
from libs.common.telemetry.http import TelemetryMiddleware
from libs.common.telemetry.tracing import configure_tracing, shutdown_tracing
from services.payments_api.acquirer import HttpAcquirer
from services.payments_api.admission import AdmissionMiddleware
from services.payments_api.bootstrap import ensure_platform
from services.payments_api.container import Container, build_container
from services.payments_api.errors import install_error_handlers
from services.payments_api.redis_client import make_redis
from services.payments_api.resilience import CircuitBreaker
from services.payments_api.routes import health, merchants, payments, webhooks
from services.payments_api.services import resolver
from services.payments_api.settings import ApiSettings

log = get_logger("payments_api")


def create_app(
    container: Container, *, bootstrap: bool = False, own_resources: bool = False
) -> FastAPI:
    """Build the app around a ready container. Tests pass their own container.

    ``own_resources=True`` (the real process) means shutdown also closes the Redis client, the
    acquirer's HTTP client and the database pool. Tests share those, so they leave it off."""

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        jobs: list[asyncio.Task[None]] = []
        if bootstrap:
            await ensure_platform(container.factory)
        if container.settings.resolver_enabled:
            jobs.append(
                asyncio.create_task(
                    resolver.run_forever(
                        container.factory,
                        container.acquirer,
                        container.settings.resolver_interval_seconds,
                        container.settings.resolver_min_age_seconds,
                    )
                )
            )
        if container.settings.reports_enabled:
            jobs.append(
                asyncio.create_task(
                    container.reports.run_forever(container.settings.report_interval_seconds)
                )
            )
        if own_resources:
            f = container.factory
            jobs += [
                asyncio.create_task(samplers.every(5, lambda: samplers.sample_outbox_lag(f))),
                asyncio.create_task(samplers.every(30, lambda: samplers.sample_payments(f))),
            ]
        try:
            yield
        finally:
            # uvicorn has already stopped accepting connections and waited for in-flight
            # requests (--timeout-graceful-shutdown) by the time this runs.
            log.info("shutting_down")
            for job in jobs:
                job.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)
            if own_resources:
                await _close_resources(container)
                shutdown_tracing()

    app = FastAPI(
        title="Ledgerpay",
        version="0.1.0",
        lifespan=lifespan,
        # Recent FastAPI versions trace every request themselves as soon as a tracer exists. That
        # would double each trace and accept the caller's trace id; TelemetryMiddleware does not.
        telemetry={"tracing": False},
    )
    app.state.container = container
    install_error_handlers(app)

    @app.middleware("http")
    async def request_id(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        rid = "req_" + new_ulid()
        request.state.request_id = rid
        bind_context(request_id=rid)
        response = await call_next(request)
        response.headers["X-Request-Id"] = rid
        return response

    app.add_middleware(TelemetryMiddleware)
    # Last added = outermost: turning a request away must cost as little as possible.
    app.add_middleware(AdmissionMiddleware, limit=container.settings.max_requests_in_flight)

    for module in (health, merchants, payments, webhooks):
        app.include_router(module.router)
    return app


async def _close_resources(container: Container) -> None:
    close = getattr(container.acquirer, "aclose", None)
    if close is not None:
        await close()
    if container.redis is not None:
        await container.redis.aclose()
    await container.engine.dispose()


def create_default_app() -> FastAPI:
    settings = ApiSettings()
    configure_logging("payments-api", settings.log_level)
    configure_tracing("payments-api", settings.trace_export, settings.trace_sample_ratio)
    engine = make_engine(settings.database_url)
    trace_engine(engine)
    factory = make_session_factory(engine)
    acquirer = HttpAcquirer(
        settings.acquirer_url, settings.acquirer_timeout_seconds, settings.acquirer_attempts
    )
    redis = make_redis(settings.redis_url, settings.redis_timeout_seconds)
    breaker = CircuitBreaker(
        window=settings.breaker_window,
        failure_ratio=settings.breaker_failure_ratio,
        open_seconds=settings.breaker_open_seconds,
    )
    container = build_container(settings, engine, factory, acquirer, redis=redis, breaker=breaker)
    return create_app(container, bootstrap=True, own_resources=True)


def openapi_schema() -> dict[str, Any]:
    """The app's OpenAPI document without needing a database (used by scripts/export_openapi)."""
    from sqlalchemy.ext.asyncio import create_async_engine

    from services.payments_api.acquirer import HttpAcquirer as _A

    settings = ApiSettings(secrets_key="")
    engine = create_async_engine(settings.database_url)
    container = build_container(
        settings, engine, make_session_factory(engine), _A(settings.acquirer_url, 1.0)
    )
    return create_app(container).openapi()
