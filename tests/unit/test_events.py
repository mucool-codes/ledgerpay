from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from libs.common.ids import new_id
from libs.events import topics
from libs.events.schemas import EventType, PaymentData, RefundData, build_event, parse_event

NOW = datetime(2026, 12, 25, 4, 0, tzinfo=UTC)


def _payment(**kw: object) -> PaymentData:
    base = dict(
        payment_id=new_id("payment"),
        merchant_id=new_id("merchant"),
        amount=50_000,
        currency="INR",
        status="captured",
        captured_amount=50_000,
        refunded_amount=0,
    )
    base.update(kw)
    return PaymentData(**base)


def test_roundtrip() -> None:
    ev = build_event(new_id("event"), EventType.PAYMENT_CAPTURED, NOW, _payment())
    again = parse_event(ev.model_dump_json())
    assert again == ev
    assert again.version == 1
    assert isinstance(again.typed_data(), PaymentData)


def test_refund_event_needs_refund_data() -> None:
    with pytest.raises(TypeError):
        build_event(new_id("event"), EventType.REFUND_CREATED, NOW, _payment())


def test_float_money_rejected() -> None:
    with pytest.raises(ValidationError):
        _payment(amount=500.0)
    with pytest.raises(ValidationError):
        _payment(amount="500")


def test_negative_money_rejected() -> None:
    with pytest.raises(ValidationError):
        _payment(refunded_amount=-1)


def test_naive_timestamp_rejected() -> None:
    with pytest.raises(ValueError, match="timezone"):
        build_event(new_id("event"), EventType.PAYMENT_CAPTURED, datetime(2026, 1, 1), _payment())


def test_unknown_field_rejected_on_parse() -> None:
    ev = build_event(new_id("event"), EventType.PAYMENT_CAPTURED, NOW, _payment())
    raw = ev.model_dump_json().replace('"amount"', '"surprise":1,"amount"')
    with pytest.raises(ValidationError):
        parse_event(raw)


def test_refund_data_valid() -> None:
    d = RefundData(
        refund_id=new_id("refund"),
        payment_id=new_id("payment"),
        merchant_id=new_id("merchant"),
        amount=100,
        currency="INR",
        status="succeeded",
        payment_status="partially_refunded",
    )
    ev = build_event(new_id("event"), EventType.REFUND_SUCCEEDED, NOW, d)
    assert parse_event(ev.model_dump_json()).typed_data() == d


def test_topics_match_spec() -> None:
    assert topics.TOPICS == {"payments.events.v1": 6, "webhooks.retry.v1": 3, "webhooks.dlq.v1": 1}
