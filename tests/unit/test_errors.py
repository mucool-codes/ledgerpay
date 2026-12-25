"""Errors that come from the server being full, not from the request."""

from __future__ import annotations

import httpx
from fastapi import FastAPI
from sqlalchemy.exc import TimeoutError as PoolTimeout

from services.payments_api.errors import install_error_handlers


async def test_no_free_database_connection_is_a_503_that_says_when_to_retry() -> None:
    app = FastAPI()
    install_error_handlers(app)

    @app.get("/full")
    async def full() -> None:
        raise PoolTimeout("QueuePool limit of size 10 overflow 0 reached")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as http:
        r = await http.get("/full")
    assert r.status_code == 503 and r.headers["Retry-After"] == "1"
    assert r.json()["error"]["code"] == "service_busy"
