"""A full server turns requests away at once, finishes the ones it let in, and stays "alive"."""

from __future__ import annotations

import asyncio

import httpx
from fastapi import FastAPI

from services.payments_api.admission import AdmissionMiddleware


async def test_requests_over_the_limit_are_turned_away_and_the_others_finish() -> None:
    app = FastAPI()
    finish = asyncio.Event()
    entered = 0

    @app.get("/work")
    async def work() -> str:
        nonlocal entered
        entered += 1
        await finish.wait()
        return "done"

    @app.get("/healthz")
    async def healthz() -> str:
        return "ok"

    app.add_middleware(AdmissionMiddleware, limit=2)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as http:
        let_in = [asyncio.create_task(http.get("/work")) for _ in range(2)]
        while entered < 2:  # noqa: ASYNC110 - the handler counts, it has no event per request
            await asyncio.sleep(0)
        refused = await http.get("/work")
        assert refused.status_code == 503 and refused.headers["Retry-After"] == "2"
        error = refused.json()["error"]
        assert error["code"] == "service_busy"
        assert error["request_id"] == refused.headers["X-Request-Id"]
        assert entered == 2
        assert (await http.get("/healthz")).status_code == 200  # must not be restarted for it

        finish.set()
        assert [r.status_code for r in await asyncio.gather(*let_in)] == [200, 200]
        assert (await http.get("/work")).status_code == 200  # there is room again


async def test_a_request_that_crashes_gives_its_place_back() -> None:
    async def crashes(scope: object, receive: object, send: object) -> None:
        raise RuntimeError

    app = AdmissionMiddleware(crashes, limit=1)
    for _ in range(3):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url="http://t"
        ) as http:
            assert (await http.get("/")).status_code == 500
