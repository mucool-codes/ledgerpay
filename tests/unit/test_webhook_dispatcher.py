"""Pure-logic tests for the events services: signing, back-off, delay queue, relay encoding."""

from __future__ import annotations

import hashlib
import hmac
import json
import random
from datetime import UTC, datetime

import pytest

from libs.common.ids import new_id
from services.outbox_relay.relay import InvalidOutboxRow, OutboxRow, encode_event
from services.webhook_dispatcher.backoff import DEFAULT_DELAYS, JITTER, MAX_ATTEMPTS, delay_after
from services.webhook_dispatcher.scheduler import DelayQueue
from services.webhook_dispatcher.signing import sign, verify
from tests.integration.events_support import approve_any_url, payment_payload

# ---------------------------------------------------------------- signing


def test_signature_matches_an_independent_hmac() -> None:
    body = b'{"event_id":"evt_x"}'
    header = sign("whsec_abc", body, 1_766_635_800)
    expected = hmac.new(b"whsec_abc", b"1766635800." + body, hashlib.sha256).hexdigest()
    assert header == f"t=1766635800,v1={expected}"


def test_verify_accepts_good_and_rejects_tampered_wrong_secret_and_replay() -> None:
    body = b'{"amount":50000}'
    t = 1_766_635_800
    header = sign("s1", body, t)
    assert verify("s1", body, header, now=t + 10)
    assert not verify("s1", b'{"amount":99999}', header, now=t + 10)  # body changed
    assert not verify("s2", body, header, now=t + 10)  # wrong secret
    assert not verify("s1", body, header, now=t + 301)  # older than 5 minutes: replay
    assert not verify("s1", body, "garbage", now=t)


# ---------------------------------------------------------------- back-off


def test_seven_attempts_means_six_waits() -> None:
    assert MAX_ATTEMPTS == 7
    assert len(DEFAULT_DELAYS) == MAX_ATTEMPTS - 1
    assert DEFAULT_DELAYS == (10, 60, 300, 1800, 7200, 21600)


@pytest.mark.parametrize("attempt", range(1, MAX_ATTEMPTS))
def test_delay_stays_inside_jitter_band(attempt: int) -> None:
    base = DEFAULT_DELAYS[attempt - 1]
    rng = random.Random(attempt)  # noqa: S311
    for _ in range(200):
        d = delay_after(attempt, rng=rng)
        assert base * (1 - JITTER) <= d <= base * (1 + JITTER)


# ---------------------------------------------------------------- delay queue


def test_delay_queue_releases_by_due_time_not_arrival() -> None:
    q: DelayQueue[str] = DelayQueue()
    p = ("t", 0)
    q.add(p, 0, due=100.0, payload="slow")
    q.add(p, 1, due=10.0, payload="fast")
    assert [i.payload for i in q.pop_due(now=50)] == ["fast"]
    assert q.seconds_until_next(50) == 50


def test_commit_never_passes_an_unfinished_message() -> None:
    q: DelayQueue[str] = DelayQueue()
    p = ("t", 0)
    q.add(p, 0, due=100.0, payload="slow")  # offset 0 waits a long time
    q.add(p, 1, due=10.0, payload="fast")
    (fast,) = q.pop_due(now=50)
    q.done(fast)
    # offset 1 is finished, but offset 0 is not: committing 2 would lose offset 0 after a crash
    assert q.commit_positions() == {p: 0}
    (slow,) = q.pop_due(now=200)
    q.done(slow)
    assert q.commit_positions() == {p: 2}


def test_skipped_message_advances_the_commit_position() -> None:
    q: DelayQueue[str] = DelayQueue()
    q.skip(("t", 0), 4)
    assert q.commit_positions() == {("t", 0): 5}


# ---------------------------------------------------------------- relay encoding

NOW = datetime(2026, 12, 25, 4, 0, tzinfo=UTC)


def _row(event_type: str, payload: dict[str, object]) -> OutboxRow:
    return OutboxRow(new_id("event"), 1, new_id("payment"), event_type, payload, NOW)


def test_encode_uses_payment_id_as_key_and_the_versioned_envelope() -> None:
    pid, mid = new_id("payment"), new_id("merchant")
    row = OutboxRow(
        new_id("event"), 1, pid, "payment.captured", payment_payload(pid, mid, "captured"), NOW
    )
    key, value = encode_event(row)
    doc = json.loads(value)
    assert key == pid.encode()
    assert (
        doc["event_id"] == row.id
        and doc["version"] == 1
        and doc["event_type"] == "payment.captured"
    )
    assert doc["data"]["amount"] == 50_000  # integer paise, not 500.0


def test_encode_rejects_a_float_amount() -> None:
    with pytest.raises(InvalidOutboxRow):
        encode_event(_row("payment.created", {"amount": 1.5}))


def test_encode_passes_internal_resend_instruction_through() -> None:
    row = _row("webhook.resend", {"event_id": new_id("event"), "requested_at": NOW.isoformat()})
    _, value = encode_event(row)
    assert json.loads(value)["event_type"] == "webhook.resend"


# ---------------------------------------------------------------- trace context

TRACEPARENT = "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"


def test_encode_carries_the_trace_context_for_known_and_internal_events() -> None:
    pid, mid = new_id("payment"), new_id("merchant")
    known = OutboxRow(
        new_id("event"),
        1,
        pid,
        "payment.captured",
        payment_payload(pid, mid, "captured"),
        NOW,
        TRACEPARENT,
    )
    assert json.loads(encode_event(known)[1])["traceparent"] == TRACEPARENT
    resend = OutboxRow(
        new_id("event"), 2, pid, "webhook.resend", {"event_id": "evt_x"}, NOW, TRACEPARENT
    )
    assert json.loads(encode_event(resend)[1])["traceparent"] == TRACEPARENT
    assert (
        json.loads(encode_event(_row("webhook.resend", {"event_id": "evt_x"}))[1]).get(
            "traceparent"
        )
        is None
    )


async def test_the_merchant_body_never_contains_the_trace_context() -> None:
    """The envelope on Kafka carries traceparent; the signed body POSTed to a merchant must not."""
    import httpx

    from libs.events.schemas import EventEnvelope
    from services.webhook_dispatcher.deliver import Deliverer

    pid, mid = new_id("payment"), new_id("merchant")
    event = EventEnvelope.model_validate(
        {
            "event_id": new_id("event"),
            "event_type": "payment.captured",
            "occurred_at": NOW.isoformat(),
            "data": payment_payload(pid, mid, "captured"),
            "traceparent": TRACEPARENT,
        }
    )
    seen: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.content)
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        deliverer = Deliverer(None, http, None, "unused", check_url=approve_any_url)  # type: ignore[arg-type]
        attempt = await deliverer._post("https://merchant.test/hook", "whsec_x", event, 1)
    assert attempt.succeeded
    assert b"traceparent" not in seen[0]
    assert json.loads(seen[0])["event_id"] == event.event_id
