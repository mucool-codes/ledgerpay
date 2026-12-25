"""Stage 4 against real PostgreSQL and real Redis: rate limit, cache, breaker, SSRF, shutdown."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import AsyncIterator, Callable

import httpx
import pytest
import pytest_asyncio
import uvicorn
from cryptography.fernet import Fernet
from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from libs.common.db import make_session_factory
from services.payments_api.bootstrap import ensure_platform
from services.payments_api.container import Container, build_container
from services.payments_api.main import create_app
from services.payments_api.ratelimit import RateLimiter
from services.payments_api.redis_client import make_redis
from services.payments_api.resilience import CircuitBreaker
from services.payments_api.settings import ApiSettings
from tests.integration.payments_api.conftest import (
    ADMIN_KEY,
    FakeAcquirer,
    Merchant,
    new_merchant,
    rows,
)

pytestmark = pytest.mark.integration

AdminHeaders = {"Authorization": f"Bearer {ADMIN_KEY}"}


@pytest_asyncio.fixture
async def redis(redis_url: str) -> AsyncIterator[Redis]:
    r = make_redis(redis_url, timeout_seconds=5.0)
    await r.flushdb()
    yield r
    await r.aclose()


MakeContainer = Callable[..., Container]


@pytest.fixture
def make_container(api_engine: AsyncEngine, acquirer: FakeAcquirer, redis: Redis) -> MakeContainer:
    def make(*, breaker: CircuitBreaker | None = None, **settings: object) -> Container:
        s = ApiSettings(
            admin_api_key=ADMIN_KEY,
            secrets_key=Fernet.generate_key().decode(),
            resolver_enabled=False,
            reports_enabled=False,
            **settings,  # type: ignore[arg-type]
        )
        return build_container(
            s, api_engine, make_session_factory(api_engine), acquirer, redis=redis, breaker=breaker
        )

    return make


async def _client(container: Container) -> httpx.AsyncClient:
    await ensure_platform(container.factory)
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(container)),
        base_url="http://test",
        timeout=60,
    )


async def _set_limit(engine: AsyncEngine, merchant: Merchant, rps: int, burst: int) -> None:
    async with engine.begin() as c:
        await c.execute(
            text(
                "UPDATE payments.merchants SET rate_limit_rps=:r, rate_limit_burst=:b WHERE id=:m"
            ),
            {"r": rps, "b": burst, "m": merchant.id},
        )


# ------------------------------------------------------------------ rate limiting
async def test_limiter_is_exact_under_concurrency(redis: Redis) -> None:
    limiter = RateLimiter(redis)
    # 0.001 tokens/s: nothing refills during the test, so exactly `burst` calls may pass.
    results = await asyncio.gather(*(limiter.take("exact", 0.001, 50) for _ in range(500)))
    assert sum(r.allowed for r in results) == 50
    assert all(r.retry_after_seconds >= 1 for r in results if not r.allowed)


async def test_buckets_are_per_key(redis: Redis) -> None:
    limiter = RateLimiter(redis)
    for _ in range(3):
        assert (await limiter.take("key_a", 0.001, 3)).allowed
    assert not (await limiter.take("key_a", 0.001, 3)).allowed
    assert (await limiter.take("key_b", 0.001, 3)).allowed  # another key is unaffected


async def test_bucket_refills_at_the_configured_rate(redis: Redis) -> None:
    limiter = RateLimiter(redis)
    assert (await limiter.take("refill", 20, 1)).allowed
    assert not (await limiter.take("refill", 20, 1)).allowed
    await asyncio.sleep(0.1)  # 20 tokens/s -> one token every 50 ms
    assert (await limiter.take("refill", 20, 1)).allowed


async def test_over_limit_gets_429_with_retry_after_and_the_standard_error_shape(
    make_container: MakeContainer, api_engine: AsyncEngine
) -> None:
    async with await _client(make_container()) as client:
        m = await new_merchant(client)
        await _set_limit(api_engine, m, rps=1, burst=5)
        # A slow-refilling bucket: 40 simultaneous reads, at most burst (+1 refill) get through.
        resp = await asyncio.gather(
            *(
                client.get("/v1/payments", headers={"Authorization": f"Bearer {m.api_key}"})
                for _ in range(40)
            )
        )
        ok = [r for r in resp if r.status_code == 200]
        limited = [r for r in resp if r.status_code == 429]
        assert len(ok) + len(limited) == 40
        assert 5 <= len(ok) <= 6
        err = limited[0]
        assert int(err.headers["Retry-After"]) >= 1
        body = err.json()["error"]
        assert body["type"] == "rate_limit_error" and body["code"] == "rate_limit_exceeded"
        assert body["request_id"] == err.headers["X-Request-Id"]


async def test_each_merchant_has_its_own_limit(
    make_container: MakeContainer, api_engine: AsyncEngine
) -> None:
    async with await _client(make_container()) as client:
        strict, relaxed = await new_merchant(client), await new_merchant(client)
        await _set_limit(api_engine, strict, rps=1, burst=2)
        await _set_limit(api_engine, relaxed, rps=1, burst=50)
        codes = []
        for m in (strict, strict, strict, relaxed, relaxed, relaxed):
            r = await client.get("/v1/payments", headers={"Authorization": f"Bearer {m.api_key}"})
            codes.append(r.status_code)
        assert codes == [200, 200, 429, 200, 200, 200]


async def test_a_dead_redis_does_not_take_the_api_down(
    make_container: MakeContainer, acquirer: FakeAcquirer
) -> None:
    container = make_container()
    async with await _client(container) as client:
        m = await new_merchant(client)
        dead = Redis.from_url(
            "redis://127.0.0.1:1/0", socket_connect_timeout=0.2, socket_timeout=0.2
        )
        container.limiter = RateLimiter(dead)
        assert container.auth_cache is not None
        container.auth_cache._redis = dead
        r = await client.get("/v1/payments", headers={"Authorization": f"Bearer {m.api_key}"})
        assert r.status_code == 200  # limiter fails open, cache falls back to PostgreSQL
        await dead.aclose()


# ------------------------------------------------------------------ cache
async def test_lookup_is_cached_and_revoke_takes_effect_on_the_next_request(
    make_container: MakeContainer, redis: Redis, api_engine: AsyncEngine
) -> None:
    async with await _client(make_container()) as client:
        m = await new_merchant(client)
        auth = {"Authorization": f"Bearer {m.api_key}"}
        key_hash = hashlib.sha256(m.api_key.encode()).hexdigest()
        assert await redis.get(f"lp:auth:{key_hash}") is None
        assert (await client.get("/v1/payments", headers=auth)).status_code == 200
        assert await redis.get(f"lp:auth:{key_hash}") is not None
        assert 0 < await redis.ttl(f"lp:auth:{key_hash}") <= 60

        # Proof the second request is served from the cache: hide the row from PostgreSQL.
        async with api_engine.begin() as c:
            await c.execute(
                text("UPDATE payments.api_keys SET key_hash = 'x' || key_hash WHERE key_hash = :h"),
                {"h": key_hash},
            )
        assert (await client.get("/v1/payments", headers=auth)).status_code == 200
        async with api_engine.begin() as c:
            await c.execute(
                text("UPDATE payments.api_keys SET key_hash = :h WHERE key_hash = 'x' || :h"),
                {"h": key_hash},
            )

        key_id = (
            await rows(
                api_engine, "SELECT id FROM payments.api_keys WHERE key_hash = :h", h=key_hash
            )
        )[0][0]
        revoke = await client.post(
            f"/v1/merchants/{m.id}/api_keys/{key_id}/revoke", headers=AdminHeaders
        )
        assert revoke.status_code == 200
        assert revoke.json()["cache_invalidated"] is True
        # The very next request fails: the cache entry is gone and PostgreSQL says revoked.
        after = await client.get("/v1/payments", headers=auth)
        assert after.status_code == 401 and after.json()["error"]["code"] == "invalid_api_key"
        assert await redis.get(f"lp:auth:{key_hash}") is None  # failures are never cached
        again = await client.post(
            f"/v1/merchants/{m.id}/api_keys/{key_id}/revoke", headers=AdminHeaders
        )
        assert again.status_code == 200  # revoking twice is harmless


async def test_wrong_keys_are_never_cached_and_unknown_key_revoke_is_404(
    make_container: MakeContainer, redis: Redis
) -> None:
    async with await _client(make_container()) as client:
        m = await new_merchant(client)
        r = await client.get("/v1/payments", headers={"Authorization": "Bearer lp_test_nope"})
        assert r.status_code == 401
        assert [k async for k in redis.scan_iter("lp:auth:*")] == []
        missing = await client.post(
            f"/v1/merchants/{m.id}/api_keys/key_missing/revoke", headers=AdminHeaders
        )
        assert missing.status_code == 404
        noadmin = await client.post(f"/v1/merchants/{m.id}/api_keys/key_x/revoke")
        assert noadmin.status_code == 401


async def test_payment_reads_are_never_cached(make_container: MakeContainer, redis: Redis) -> None:
    async with await _client(make_container()) as client:
        m = await new_merchant(client)
        pid = await m.authorized_payment()
        assert (await m.get(pid))["status"] == "authorized"
        assert (await m.capture(pid)).status_code == 200
        assert (await m.get(pid))["status"] == "captured"  # not a stale authorized copy
        assert {k.decode() async for k in redis.scan_iter("*")} <= {
            k.decode() async for k in redis.scan_iter("lp:*")
        }
        assert [k async for k in redis.scan_iter("lp:pay*")] == []


async def test_readyz_pings_redis(make_container: MakeContainer) -> None:
    async with await _client(make_container()) as client:
        r = await client.get("/readyz")
        assert r.json()["checks"]["redis"] is True


# ------------------------------------------------------------------ circuit breaker
async def test_open_breaker_fails_fast_with_503_and_the_bank_is_not_called(
    make_container: MakeContainer, acquirer: FakeAcquirer
) -> None:
    acquirer.mode = "timeout"  # every call: the bank is unreachable
    breaker = CircuitBreaker(window=4, failure_ratio=0.5, open_seconds=30)
    async with await _client(make_container(breaker=breaker)) as client:
        m = await new_merchant(client)
        for _ in range(4):  # unknown outcome: payment stays `created` for the resolver
            r = await m.create_payment()
            assert r.status_code == 201 and r.json()["status"] == "created"
        assert breaker.state == "open"
        calls = len(acquirer.authorize_calls)
        r = await m.create_payment()
        assert r.status_code == 503
        assert r.json()["error"]["code"] == "acquirer_unavailable"
        assert 1 <= int(r.headers["Retry-After"]) <= 30
        assert len(acquirer.authorize_calls) == calls  # failed fast: no call to the bank
        # Reads and other merchants' non-acquirer routes still work.
        assert (await client.get("/healthz")).status_code == 200


# ------------------------------------------------------------------ SSRF at registration
async def _create_with_url(client: httpx.AsyncClient, url: str, key: str) -> httpx.Response:
    return await client.post(
        "/v1/merchants",
        json={"name": "SSRF Co", "webhook_url": url},
        headers={**AdminHeaders, "Idempotency-Key": key},
    )


@pytest.mark.parametrize(
    "url",
    [
        "http://169.254.169.254/latest/meta-data/",
        "http://127.0.0.1:5432/",
        "http://localhost/hook",
        "http://10.1.2.3/hook",
        "http://[::1]/hook",
        "ftp://example.com/hook",
    ],
)
async def test_private_webhook_urls_are_rejected_at_registration(
    make_container: MakeContainer, api_engine: AsyncEngine, url: str
) -> None:
    async with await _client(make_container()) as client:
        r = await _create_with_url(client, url, f"ssrf-{url}")
        assert r.status_code == 422 and r.json()["error"]["code"] == "invalid_webhook_url"
    count = await rows(
        api_engine, "SELECT count(*) FROM payments.merchants WHERE webhook_url = :u", u=url
    )
    assert count[0][0] == 0


async def test_private_url_exception_is_explicit(make_container: MakeContainer) -> None:
    async with await _client(make_container(allow_private_webhook_urls=True)) as client:
        r = await _create_with_url(client, "http://merchant-server:9001/webhook", "local-ok")
        assert r.status_code == 201  # Compose service name: unresolvable here, allowed anyway
        r = await _create_with_url(client, "http://127.0.0.1:9001/webhook", "local-ok-2")
        assert r.status_code == 201


# ------------------------------------------------------------------ graceful shutdown
async def test_sigterm_style_shutdown_finishes_the_in_flight_request(
    make_container: MakeContainer, acquirer: FakeAcquirer
) -> None:
    """uvicorn's SIGTERM handler sets ``should_exit``; the slow payment must still complete."""
    acquirer.gate = asyncio.Event()
    app = create_app(make_container())
    server = uvicorn.Server(
        uvicorn.Config(
            app, host="127.0.0.1", port=0, log_level="warning", timeout_graceful_shutdown=20
        )
    )
    serving = asyncio.create_task(server.serve())
    while not server.started:  # noqa: ASYNC110 (uvicorn exposes a flag, not an event)
        await asyncio.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=30) as http:
        m = await new_merchant(http)
        slow = asyncio.create_task(m.create_payment())
        await asyncio.wait_for(acquirer.entered.wait(), 10)  # request is inside the bank call
        server.should_exit = True  # what SIGTERM does
        await asyncio.sleep(0.3)
        assert not slow.done() and not serving.done()  # still waiting for the in-flight request
        acquirer.gate.set()
        r = await slow
    assert r.status_code == 201 and r.json()["status"] == "authorized"
    await asyncio.wait_for(serving, 10)  # and then the server exits on its own
