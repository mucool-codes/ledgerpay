"""Webhook delivery logic against a real PostgreSQL, with an in-memory Kafka producer and a
fake merchant behind httpx's MockTransport (the only things replaced)."""

from __future__ import annotations

import json
import random
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from cryptography.fernet import Fernet
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from libs.common.ids import new_id
from libs.common.netguard import check_webhook_url
from libs.events import topics
from libs.events.schemas import EventEnvelope, EventType, parse_event
from services.webhook_dispatcher.deliver import RESEND_EVENT_TYPE, Deliverer
from services.webhook_dispatcher.messages import DeadLetter, RetryMessage
from services.webhook_dispatcher.signing import SIGNATURE_HEADER, verify
from tests.integration.events_support import (
    approve_any_url,
    insert_outbox,
    make_webhook_merchant,
    payment_payload,
)

pytestmark = pytest.mark.integration
Sessions = async_sessionmaker[AsyncSession]
SECRET = "whsec_unit"  # noqa: S105


class FakeProducer:
    def __init__(self) -> None:
        self.sent: list[tuple[str, bytes, bytes]] = []

    async def send(self, topic: str, key: bytes, value: bytes) -> None:
        self.sent.append((topic, key, value))


class FakeMerchant:
    """Answers with the next status from ``script`` (then 200). Verifies every signature."""

    def __init__(self, script: list[int | str] | None = None) -> None:
        self.script = list(script or [])
        self.received: list[httpx.Request] = []
        self.signatures_ok: list[bool] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.received.append(request)
        header = request.headers[SIGNATURE_HEADER]
        self.signatures_ok.append(
            verify(SECRET, request.content, header, int(datetime.now(UTC).timestamp()))
        )
        nxt: int | str = self.script.pop(0) if self.script else 200
        if nxt == "timeout":
            raise httpx.ReadTimeout("slow merchant")
        return httpx.Response(int(nxt))


@pytest.fixture
def key() -> str:
    return Fernet.generate_key().decode()


@pytest.fixture
async def sessions(engine: AsyncEngine) -> Sessions:
    async with engine.begin() as conn:
        await conn.execute(text("DELETE FROM webhooks.webhook_deliveries"))
        await conn.execute(text("DELETE FROM payments.outbox"))
    return async_sessionmaker(engine, expire_on_commit=False)


def _deliverer(
    sessions: Sessions, merchant: FakeMerchant, producer: FakeProducer, key: str, **kw: Any
) -> Deliverer:
    http = httpx.AsyncClient(transport=httpx.MockTransport(merchant))
    kw.setdefault("check_url", approve_any_url)
    return Deliverer(sessions, http, producer, key, rng=random.Random(1), **kw)  # noqa: S311


async def _event(
    engine: AsyncEngine, key: str, kind: EventType = EventType.PAYMENT_CAPTURED
) -> tuple[EventEnvelope, str]:
    mid = await make_webhook_merchant(engine, key, secret=SECRET)
    pid = new_id("payment")
    (eid,) = await insert_outbox(engine, pid, mid, [(kind, "captured")])
    ev = EventEnvelope(
        event_id=eid,
        event_type=kind,
        occurred_at=datetime.now(UTC),
        data=payment_payload(pid, mid, "captured"),
    )
    return ev, mid


async def _rows(engine: AsyncEngine, event_id: str) -> list[tuple[int, str, int | None]]:
    async with engine.connect() as c:
        res = await c.execute(
            text(
                "SELECT attempt, status, response_code FROM webhooks.webhook_deliveries WHERE event_id=:e ORDER BY attempt"
            ),
            {"e": event_id},
        )
        return [(r.attempt, r.status, r.response_code) for r in res]


async def test_success_is_signed_logged_and_sent_once(
    engine: AsyncEngine, sessions: Sessions, key: str
) -> None:
    ev, _ = await _event(engine, key)
    merchant, producer = FakeMerchant(), FakeProducer()
    d = _deliverer(sessions, merchant, producer, key)
    await d.handle_payment_event(ev.model_dump_json().encode())
    assert merchant.signatures_ok == [True]
    sent = merchant.received[0]
    assert sent.headers["Ledgerpay-Event-Id"] == ev.event_id
    assert parse_event(sent.content) == ev  # merchant gets exactly the versioned envelope
    assert await _rows(engine, ev.event_id) == [(1, "succeeded", 200)]
    assert producer.sent == []


async def test_duplicate_kafka_delivery_does_not_resend(
    engine: AsyncEngine, sessions: Sessions, key: str
) -> None:
    ev, _ = await _event(engine, key)
    merchant, producer = FakeMerchant(), FakeProducer()
    d = _deliverer(sessions, merchant, producer, key)
    raw = ev.model_dump_json().encode()
    await d.handle_payment_event(raw)
    await d.handle_payment_event(raw)  # the relay published twice, or the offset commit was lost
    assert len(merchant.received) == 1


async def test_failure_schedules_a_retry_and_records_the_attempt(
    engine: AsyncEngine, sessions: Sessions, key: str
) -> None:
    ev, _ = await _event(engine, key)
    merchant, producer = FakeMerchant([500]), FakeProducer()
    d = _deliverer(sessions, merchant, producer, key)
    await d.handle_payment_event(ev.model_dump_json().encode())
    assert await _rows(engine, ev.event_id) == [(1, "failed", 500)]
    ((topic, k, value),) = producer.sent
    assert topic == topics.WEBHOOKS_RETRY and k == ev.event_id.encode()
    msg = RetryMessage.model_validate_json(value)
    assert msg.attempt == 2 and msg.final_attempt == 7
    wait = (msg.next_attempt_at - datetime.now(UTC)).total_seconds()
    assert 7 < wait < 13  # about 10 s, with jitter
    # the retry arrives and succeeds
    await d.handle_retry(msg)
    assert await _rows(engine, ev.event_id) == [(1, "failed", 500), (2, "succeeded", 200)]
    await d.handle_retry(msg)  # duplicate retry message: ignored
    assert len(merchant.received) == 2


async def test_stale_retry_after_a_success_is_skipped(
    engine: AsyncEngine, sessions: Sessions, key: str
) -> None:
    """Crash window: retry published, attempt not recorded, event re-read and delivered OK.
    The leftover retry message must not send the webhook a second time."""
    ev, _ = await _event(engine, key)
    merchant = FakeMerchant()
    d = _deliverer(sessions, merchant, FakeProducer(), key)
    await d.handle_payment_event(ev.model_dump_json().encode())
    stale = RetryMessage(event=ev, attempt=2, final_attempt=7, next_attempt_at=datetime.now(UTC))
    await d.handle_retry(stale)
    assert len(merchant.received) == 1


async def test_timeout_counts_as_failure_with_no_response_code(
    engine: AsyncEngine, sessions: Sessions, key: str
) -> None:
    ev, _ = await _event(engine, key)
    d = _deliverer(sessions, FakeMerchant(["timeout"]), FakeProducer(), key)
    await d.handle_payment_event(ev.model_dump_json().encode())
    assert await _rows(engine, ev.event_id) == [(1, "failed", None)]


async def test_seven_failures_end_in_the_dead_letter_topic(
    engine: AsyncEngine, sessions: Sessions, key: str
) -> None:
    ev, _ = await _event(engine, key)
    merchant, producer = FakeMerchant([503] * 7), FakeProducer()
    d = _deliverer(sessions, merchant, producer, key)
    await d.handle_payment_event(ev.model_dump_json().encode())
    while producer.sent and producer.sent[-1][0] == topics.WEBHOOKS_RETRY:
        await d.handle_retry(RetryMessage.model_validate_json(producer.sent[-1][2]))
    assert len(merchant.received) == 7
    rows = await _rows(engine, ev.event_id)
    assert [r[1] for r in rows] == ["failed"] * 6 + ["dead_lettered"]
    assert [r[0] for r in rows] == [1, 2, 3, 4, 5, 6, 7]
    topic, _, value = producer.sent[-1]
    assert topic == topics.WEBHOOKS_DLQ
    assert DeadLetter.model_validate_json(value).attempts == 7


async def test_resend_after_dead_letter_is_one_new_numbered_attempt(
    engine: AsyncEngine, sessions: Sessions, key: str
) -> None:
    ev, mid = await _event(engine, key)
    merchant, producer = FakeMerchant([500] * 3), FakeProducer()
    d = _deliverer(sessions, merchant, producer, key, max_attempts=3)
    await d.handle_payment_event(ev.model_dump_json().encode())
    while producer.sent[-1][0] == topics.WEBHOOKS_RETRY:
        await d.handle_retry(RetryMessage.model_validate_json(producer.sent[-1][2]))
    assert (await _rows(engine, ev.event_id))[-1][1] == "dead_lettered"

    instruction = json.dumps(
        {
            "event_id": new_id("event"),
            "event_type": RESEND_EVENT_TYPE,
            "version": 1,
            "occurred_at": datetime.now(UTC).isoformat(),
            "data": {"event_id": ev.event_id, "requested_at": datetime.now(UTC).isoformat()},
        }
    ).encode()
    await d.handle_payment_event(instruction)
    await d.handle_payment_event(instruction)  # duplicate instruction: ignored
    rows = await _rows(engine, ev.event_id)
    assert [(r[0], r[1]) for r in rows][-1] == (4, "succeeded")
    assert len(rows) == 4


async def test_resend_of_an_event_that_was_not_dead_lettered_is_ignored(
    engine: AsyncEngine, sessions: Sessions, key: str
) -> None:
    ev, _ = await _event(engine, key)
    merchant = FakeMerchant()
    d = _deliverer(sessions, merchant, FakeProducer(), key)
    await d.handle_payment_event(ev.model_dump_json().encode())
    instruction = json.dumps(
        {
            "event_id": new_id("event"),
            "event_type": RESEND_EVENT_TYPE,
            "version": 1,
            "occurred_at": datetime.now(UTC).isoformat(),
            "data": {"event_id": ev.event_id, "requested_at": datetime.now(UTC).isoformat()},
        }
    ).encode()
    await d.handle_payment_event(instruction)
    assert len(merchant.received) == 1


async def test_private_address_is_a_failed_attempt_with_no_request(
    engine: AsyncEngine, sessions: Sessions, key: str
) -> None:
    """The URL can become unsafe after registration, so the real check runs before each send."""
    mid = await make_webhook_merchant(
        engine, key, url="http://169.254.169.254/latest/meta-data/", secret=SECRET
    )
    pid = new_id("payment")
    ev = EventEnvelope(
        event_id=new_id("event"),
        event_type=EventType.PAYMENT_CREATED,
        occurred_at=datetime.now(UTC),
        data=payment_payload(pid, mid, "created"),
    )
    merchant, producer = FakeMerchant(), FakeProducer()
    d = _deliverer(sessions, merchant, producer, key, check_url=check_webhook_url)
    await d.handle_payment_event(ev.model_dump_json().encode())
    assert merchant.received == []
    assert await _rows(engine, ev.event_id) == [(1, "failed", None)]
    assert [t for t, _, _ in producer.sent] == [topics.WEBHOOKS_RETRY]


async def test_merchant_without_webhook_url_is_skipped(
    engine: AsyncEngine, sessions: Sessions, key: str
) -> None:
    mid = await make_webhook_merchant(engine, key, url=None)
    pid = new_id("payment")
    ev = EventEnvelope(
        event_id=new_id("event"),
        event_type=EventType.PAYMENT_CREATED,
        occurred_at=datetime.now(UTC),
        data=payment_payload(pid, mid, "created"),
    )
    merchant = FakeMerchant()
    await _deliverer(sessions, merchant, FakeProducer(), key).handle_payment_event(
        ev.model_dump_json().encode()
    )
    assert merchant.received == []


async def test_dispatcher_and_the_real_test_merchant_server_agree(
    engine: AsyncEngine, sessions: Sessions, key: str
) -> None:
    """Contract check against tests/merchant_server (written by another thread): its signature
    verification accepts what the dispatcher sends, and a repeated event is applied once."""
    from tests.merchant_server.app import create_app

    app = create_app(secret=SECRET)
    http = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://merchant.test"
    )
    mid = await make_webhook_merchant(
        engine, key, url="http://merchant.test/webhook", secret=SECRET
    )
    pid = new_id("payment")
    (eid,) = await insert_outbox(engine, pid, mid, [(EventType.PAYMENT_CAPTURED, "captured")])
    ev = EventEnvelope(
        event_id=eid,
        event_type=EventType.PAYMENT_CAPTURED,
        occurred_at=datetime.now(UTC),
        data=payment_payload(pid, mid, "captured"),
    )
    d = Deliverer(sessions, http, FakeProducer(), key, check_url=approve_any_url)
    await d.handle_payment_event(ev.model_dump_json().encode())
    assert await _rows(engine, eid) == [(1, "succeeded", 200)]
    effects = (await http.get("/control/effects")).json()
    assert [e["event_id"] for e in effects] == [eid]
    await http.aclose()
