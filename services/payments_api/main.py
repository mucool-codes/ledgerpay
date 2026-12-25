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
from services.payments_api.acquirer import HttpAcquirer
from services.payments_api.bootstrap import ensure_platform
from services.payments_api.container import Container, build_container
from services.payments_api.errors import install_error_handlers
from services.payments_api.routes import health, merchants, payments, webhooks
from services.payments_api.services import resolver
from services.payments_api.settings import ApiSettings

log = get_logger("payments_api")


def create_app(container: Container, *, bootstrap: bool = False) -> FastAPI:
    """Build the app around a ready container. Tests pass their own container."""

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        task: asyncio.Task[None] | None = None
        if bootstrap:
            await ensure_platform(container.factory)
        if container.settings.resolver_enabled:
            task = asyncio.create_task(
                resolver.run_forever(
                    container.factory,
                    container.acquirer,
                    container.settings.resolver_interval_seconds,
                    container.settings.resolver_min_age_seconds,
                )
            )
        try:
            yield
        finally:
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

    app = FastAPI(title="Ledgerpay", version="0.1.0", lifespan=lifespan)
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

    for module in (health, merchants, payments, webhooks):
        app.include_router(module.router)
    return app


def create_default_app() -> FastAPI:
    settings = ApiSettings()
    configure_logging("payments-api", settings.log_level)
    engine = make_engine(settings.database_url)
    factory = make_session_factory(engine)
    acquirer = HttpAcquirer(
        settings.acquirer_url, settings.acquirer_timeout_seconds, settings.acquirer_attempts
    )
    return create_app(build_container(settings, engine, factory, acquirer), bootstrap=True)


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
