"""Liveness, readiness and Prometheus metrics."""

from __future__ import annotations

import asyncio
from urllib.parse import urlparse

from fastapi import APIRouter
from fastapi.responses import JSONResponse, Response
from prometheus_client import CONTENT_TYPE_LATEST
from sqlalchemy import text

from libs.common.telemetry.metrics import render_metrics
from services.payments_api.deps import Cont

router = APIRouter(tags=["health"])


async def _tcp_ok(host: str, port: int, wait: float = 1.0) -> bool:
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(host, port), wait)
    except (OSError, TimeoutError):
        return False
    writer.close()
    return True


@router.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/metrics", response_class=Response)
async def metrics() -> Response:
    return Response(render_metrics(), media_type=CONTENT_TYPE_LATEST)


@router.get("/readyz")
async def readyz(c: Cont) -> JSONResponse:
    checks: dict[str, bool] = {}
    try:
        async with c.factory() as s:
            await s.execute(text("SELECT 1"))
        checks["postgres"] = True
    except Exception:
        checks["postgres"] = False
    if c.redis is not None:
        try:
            checks["redis"] = bool(await c.redis.ping())
        except Exception:
            checks["redis"] = False
    else:
        redis = urlparse(c.settings.redis_url)
        checks["redis"] = await _tcp_ok(redis.hostname or "localhost", redis.port or 6379)
    host, _, port = c.settings.kafka_bootstrap.split(",")[0].partition(":")
    checks["kafka"] = await _tcp_ok(host, int(port or 9092))
    ok = all(checks.values())
    return JSONResponse(
        {"status": "ready" if ok else "not_ready", "checks": checks}, status_code=200 if ok else 503
    )
