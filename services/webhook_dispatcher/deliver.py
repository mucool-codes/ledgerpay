"""Deliver one event to one merchant, record the attempt, and decide what happens next.

Order of side effects for every attempt, chosen so a crash can repeat work but never lose it:

1. POST to the merchant (a crash here repeats the POST: at-least-once, merchants de-duplicate
   on ``Ledgerpay-Event-Id``).
2. If it failed: publish the next retry to Kafka (or the dead-letter message).
3. Write the attempt into ``webhooks.webhook_deliveries``.
4. The caller commits the Kafka offset.

A message whose attempt already has a row is skipped, so redelivery by Kafka is harmless.
"""

from __future__ import annotations

import asyncio
import json
import random
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

import httpx
from opentelemetry.trace import SpanKind
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from libs.common.crypto import decrypt_secret
from libs.common.ids import new_id
from libs.common.logging import bind_context, get_logger
from libs.common.netguard import check_webhook_url
from libs.common.telemetry.metrics import observe_webhook_attempt
from libs.common.telemetry.tracing import resumed_span
from libs.events import topics
from libs.events.schemas import EventEnvelope, EventType
from services.webhook_dispatcher.backoff import DEFAULT_DELAYS, MAX_ATTEMPTS, delay_after
from services.webhook_dispatcher.messages import DeadLetter, RetryMessage
from services.webhook_dispatcher.safe_http import UrlCheck, post_to_checked_address
from services.webhook_dispatcher.signing import SIGNATURE_HEADER, sign

log = get_logger("webhook_dispatcher")

RESEND_EVENT_TYPE = "webhook.resend"


class Producer(Protocol):
    async def send(self, topic: str, key: bytes, value: bytes) -> None:
        """Send one message and return after Kafka acknowledged it."""


@dataclass(frozen=True)
class Attempt:
    succeeded: bool
    response_code: int | None
    latency_ms: int


class Deliverer:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        http: httpx.AsyncClient,
        producer: Producer,
        secrets_key: str,
        *,
        delays: tuple[float, ...] = DEFAULT_DELAYS,
        max_attempts: int = MAX_ATTEMPTS,
        timeout: float = 5.0,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        rng: random.Random | None = None,
        retry_topic: str = topics.WEBHOOKS_RETRY,
        dlq_topic: str = topics.WEBHOOKS_DLQ,
        check_url: UrlCheck = check_webhook_url,
    ) -> None:
        self.sessions = sessions
        self.http = http
        self.producer = producer
        self.secrets_key = secrets_key
        self.delays = delays
        self.max_attempts = max_attempts
        self.timeout = timeout
        self.clock = clock
        self.rng = rng
        self.retry_topic = retry_topic
        self.dlq_topic = dlq_topic
        self.check_url = check_url

    # ------------------------------------------------------------------ entry points
    async def handle_payment_event(self, raw: bytes) -> None:
        """A message from payments.events.v1."""
        doc = json.loads(raw)
        with resumed_span(
            "webhook deliver",
            doc.get("traceparent"),
            SpanKind.CONSUMER,
            event_id=str(doc.get("event_id")),
            event_type=str(doc.get("event_type")),
        ):
            await self._handle_event(doc)

    async def _handle_event(self, doc: dict[str, Any]) -> None:
        if doc.get("event_type") == RESEND_EVENT_TYPE:
            await self._handle_resend(doc)
            return
        event = EventEnvelope.model_validate(doc)
        bind_context(event_id=event.event_id)
        if await self._attempts_recorded(event.event_id) > 0:
            log.info("duplicate_event_skipped")
            return
        await self._deliver(event, attempt=1, final_attempt=self.max_attempts)

    async def handle_retry(self, message: RetryMessage) -> None:
        """A due message from webhooks.retry.v1. It joins the trace of the original event."""
        with resumed_span(
            "webhook retry",
            message.event.traceparent,
            SpanKind.CONSUMER,
            event_id=message.event.event_id,
            event_type=message.event.event_type.value,
            attempt=message.attempt,
        ):
            await self._handle_retry(message)

    async def _handle_retry(self, message: RetryMessage) -> None:
        bind_context(event_id=message.event.event_id)
        if await self._max_attempt(message.event.event_id) >= message.attempt:
            log.info("duplicate_retry_skipped", attempt=message.attempt)
            return
        if await self._is_settled(message.event.event_id):
            # A crash between "publish retry" and "record attempt" can leave a stale retry
            # behind an attempt that later succeeded.
            log.info("stale_retry_skipped", attempt=message.attempt)
            return
        await self._deliver(message.event, message.attempt, message.final_attempt)

    # ------------------------------------------------------------------ delivery
    async def _deliver(self, event: EventEnvelope, attempt: int, final_attempt: int) -> None:
        merchant_id = str(event.data["merchant_id"])
        bind_context(merchant_id=merchant_id, payment_id=str(event.data["payment_id"]))
        target = await self._merchant_target(merchant_id)
        if target is None:
            log.info("merchant_has_no_webhook", merchant_id=merchant_id)
            return
        url, secret = target
        result = await self._post(url, secret, event, attempt)
        now = self.clock()
        if result.succeeded:
            await self._record(event, merchant_id, attempt, "succeeded", result, None)
            return
        if attempt < final_attempt:
            wait = delay_after(attempt, self.delays, self.rng)
            due = now + timedelta(seconds=wait)
            retry = RetryMessage(
                event=event, attempt=attempt + 1, final_attempt=final_attempt, next_attempt_at=due
            )
            await self.producer.send(
                self.retry_topic, event.event_id.encode(), retry.model_dump_json().encode()
            )
            await self._record(event, merchant_id, attempt, "failed", result, due)
            return
        dead = DeadLetter(
            event=event,
            attempts=attempt,
            last_response_code=result.response_code,
            dead_lettered_at=now,
        )
        await self.producer.send(
            self.dlq_topic, event.event_id.encode(), dead.model_dump_json().encode()
        )
        await self._record(event, merchant_id, attempt, "dead_lettered", result, None)
        log.warning("event_dead_lettered", merchant_id=merchant_id, attempts=attempt)

    async def _post(self, url: str, secret: str, event: EventEnvelope, attempt: int) -> Attempt:
        # traceparent is internal plumbing; the merchant's signed body never carries it.
        body = event.model_dump_json(exclude={"traceparent"}).encode()
        timestamp = int(self.clock().timestamp())
        headers = {
            "Content-Type": "application/json",
            SIGNATURE_HEADER: sign(secret, body, timestamp),
            "Ledgerpay-Event-Id": event.event_id,
            "Ledgerpay-Attempt": str(attempt),
        }
        started = time.monotonic()
        code: int | None
        try:
            # One limit for the whole attempt: DNS, connect, TLS, request and response.
            async with asyncio.timeout(self.timeout):
                resp = await post_to_checked_address(
                    self.http,
                    self.check_url,
                    url,
                    content=body,
                    headers=headers,
                    timeout=self.timeout,
                )
            code = resp.status_code
        except (httpx.HTTPError, httpx.InvalidURL, TimeoutError, ValueError) as exc:
            # ValueError covers UnsafeWebhookUrl and hostnames that cannot be encoded: no request
            # was made, and it counts as a failed attempt like any other.
            code = None
            log.info("webhook_attempt_error", attempt=attempt, error=type(exc).__name__)
        latency = int((time.monotonic() - started) * 1000)
        return Attempt(code is not None and 200 <= code < 300, code, latency)

    # ------------------------------------------------------------------ re-send
    async def _handle_resend(self, doc: dict[str, Any]) -> None:
        """Instruction written by the payments API (POST /v1/webhook_deliveries/{id}/retry).
        One immediate attempt, numbered after the last one. A second copy of the same
        instruction is ignored because by then the last attempt is newer than the request."""
        original_id = str(doc["data"]["event_id"])
        requested_at = datetime.fromisoformat(str(doc["data"]["requested_at"]))
        bind_context(event_id=original_id)
        async with self.sessions() as s:
            last = (
                await s.execute(
                    text(
                        "SELECT attempt, status, created_at FROM webhooks.webhook_deliveries"
                        " WHERE event_id = :e ORDER BY attempt DESC LIMIT 1"
                    ),
                    {"e": original_id},
                )
            ).first()
            row = (
                await s.execute(
                    text(
                        "SELECT id, event_type, payload, created_at FROM payments.outbox"
                        " WHERE id = :e"
                    ),
                    {"e": original_id},
                )
            ).first()
        if last is None or last.status != "dead_lettered" or last.created_at >= requested_at:
            log.info("resend_ignored")
            return
        if row is None:
            log.warning("resend_original_missing")
            return
        event = EventEnvelope(
            event_id=row.id,
            event_type=EventType(row.event_type),
            occurred_at=row.created_at,
            data=row.payload,
        )
        attempt = int(last.attempt) + 1
        await self._deliver(event, attempt=attempt, final_attempt=attempt)

    # ------------------------------------------------------------------ database
    async def _merchant_target(self, merchant_id: str) -> tuple[str, str] | None:
        async with self.sessions() as s:
            row = (
                await s.execute(
                    text(
                        "SELECT webhook_url, webhook_secret_encrypted FROM payments.merchants"
                        " WHERE id = :m"
                    ),
                    {"m": merchant_id},
                )
            ).first()
        if row is None or not row.webhook_url or not row.webhook_secret_encrypted:
            return None
        return str(row.webhook_url), decrypt_secret(row.webhook_secret_encrypted, self.secrets_key)

    async def _attempts_recorded(self, event_id: str) -> int:
        async with self.sessions() as s:
            return int(
                (
                    await s.execute(
                        text(
                            "SELECT count(*) FROM webhooks.webhook_deliveries WHERE event_id = :e"
                        ),
                        {"e": event_id},
                    )
                ).scalar_one()
            )

    async def _is_settled(self, event_id: str) -> bool:
        async with self.sessions() as s:
            return bool(
                (
                    await s.execute(
                        text(
                            "SELECT EXISTS (SELECT 1 FROM webhooks.webhook_deliveries"
                            " WHERE event_id = :e AND status IN ('succeeded', 'dead_lettered'))"
                        ),
                        {"e": event_id},
                    )
                ).scalar_one()
            )

    async def _max_attempt(self, event_id: str) -> int:
        async with self.sessions() as s:
            return int(
                (
                    await s.execute(
                        text(
                            "SELECT coalesce(max(attempt), 0) FROM webhooks.webhook_deliveries"
                            " WHERE event_id = :e"
                        ),
                        {"e": event_id},
                    )
                ).scalar_one()
            )

    async def _record(
        self,
        event: EventEnvelope,
        merchant_id: str,
        attempt: int,
        status: str,
        result: Attempt,
        next_attempt_at: datetime | None,
    ) -> None:
        async with self.sessions() as s, s.begin():
            await s.execute(
                text(
                    "INSERT INTO webhooks.webhook_deliveries"
                    " (id, event_id, merchant_id, attempt, status, response_code, latency_ms,"
                    "  next_attempt_at)"
                    " VALUES (:id, :e, :m, :a, :st, :rc, :lat, :nxt)"
                    " ON CONFLICT (event_id, attempt) DO NOTHING"
                ),
                {
                    "id": new_id("webhook_delivery"),
                    "e": event.event_id,
                    "m": merchant_id,
                    "a": attempt,
                    "st": status,
                    "rc": result.response_code,
                    "lat": result.latency_ms,
                    "nxt": next_attempt_at,
                },
            )
        observe_webhook_attempt(attempt, status, result.latency_ms)
        log.info(
            "webhook_attempt_recorded", attempt=attempt, status=status, code=result.response_code
        )
