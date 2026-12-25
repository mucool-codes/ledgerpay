"""No secret appears in logs. Runs a realistic session at DEBUG level, captures everything the
process writes to stdout, and greps it for every secret the session touched."""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Iterator

import httpx
import pytest
import structlog
from cryptography.fernet import Fernet
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine

from libs.common.db import make_session_factory
from libs.common.logging import configure_logging, get_logger
from services.payments_api.bootstrap import ensure_platform
from services.payments_api.container import build_container
from services.payments_api.main import create_app
from services.payments_api.redis_client import make_redis
from services.payments_api.resilience import CircuitBreaker
from services.payments_api.settings import ApiSettings
from tests.integration.payments_api.conftest import ADMIN_KEY, FakeAcquirer, new_merchant

pytestmark = pytest.mark.integration

SECRETS_KEY = Fernet.generate_key().decode()  # random per run, so no key literal is committed


@pytest.fixture
def restore_logging() -> Iterator[None]:
    """configure_logging replaces the root handlers; put them back so other tests are unaffected."""
    root = logging.getLogger()
    handlers, level = list(root.handlers), root.level
    config = structlog.get_config()
    yield
    root.handlers[:] = handlers
    root.setLevel(level)
    structlog.configure(**config)


@pytest.mark.usefixtures("restore_logging")
async def test_no_secret_reaches_the_logs(
    api_engine: AsyncEngine,
    redis_url: str,
    acquirer: FakeAcquirer,
    capsys: pytest.CaptureFixture[str],
) -> None:
    configure_logging("payments-api", "DEBUG")
    logging.getLogger().setLevel(logging.DEBUG)
    redis: Redis = make_redis(redis_url, 5.0)
    await redis.flushdb()
    settings = ApiSettings(
        admin_api_key=ADMIN_KEY,
        secrets_key=SECRETS_KEY,
        resolver_enabled=False,
        reports_enabled=False,
    )
    factory = make_session_factory(api_engine)
    await ensure_platform(factory)
    container = build_container(
        settings,
        api_engine,
        factory,
        acquirer,
        redis=redis,
        breaker=CircuitBreaker(window=4, open_seconds=30),
    )
    transport = httpx.ASGITransport(app=create_app(container), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://test", timeout=60) as c:
        # No webhook_url: its outbox rows would otherwise be delivered by the webhook pipeline test
        # (which drains the whole outbox) using a different secrets key.
        m = await new_merchant(c)
        pid = await m.captured_payment()
        assert (await m.refund(pid, 100)).status_code == 201
        await m.get(pid)
        bad = "lp_test_this-is-a-wrong-but-key-shaped-token"
        await c.get("/v1/payments", headers={"Authorization": f"Bearer {bad}"})
        await c.post("/v1/payments", json={"amount": "x"}, headers=m.headers())  # validation
        await c.get("/v1/payments", headers={"Authorization": f"Bearer {ADMIN_KEY}"})  # wrong kind
        await c.post(
            "/v1/merchants",
            json={"name": "x", "webhook_url": "http://169.254.169.254/"},
            headers={"Authorization": f"Bearer {ADMIN_KEY}", "Idempotency-Key": "ssrf-log"},
        )
        acquirer.mode = "timeout"
        for _ in range(5):  # opens the breaker, then a 503
            await m.create_payment()
        # The most careless thing a developer can do, to prove the redactor is on.
        get_logger("test").info(
            "careless", api_key=m.api_key, headers={"Authorization": f"Bearer {m.api_key}"}
        )
        await container.redis.flushdb()  # type: ignore[union-attr]

    out = capsys.readouterr().out
    assert '"event"' in out and "request_id" in out  # we really captured structured logs
    assert "[REDACTED]" in out  # the careless log line above was scrubbed, not skipped
    secrets = {
        "admin key": ADMIN_KEY,
        "secrets (Fernet) key": SECRETS_KEY,
        "merchant api key": m.api_key,
        "api key secret part": m.api_key.split("_", 2)[2],
        "api key hash": hashlib.sha256(m.api_key.encode()).hexdigest(),
        "webhook secret": m.webhook_secret,
        "webhook secret body": m.webhook_secret.removeprefix("whsec_"),
        "rejected token": bad,
    }
    leaked = [name for name, value in secrets.items() if value in out]
    assert leaked == [], f"secrets found in logs: {leaked}"
    await redis.aclose()
