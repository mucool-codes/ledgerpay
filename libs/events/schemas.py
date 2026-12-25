"""Versioned event schemas. Money is an integer count of paise, never a float."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt

Paise = Annotated[StrictInt, Field(ge=0)]


class EventType(StrEnum):
    PAYMENT_CREATED = "payment.created"
    PAYMENT_AUTHORIZED = "payment.authorized"
    PAYMENT_CAPTURED = "payment.captured"
    PAYMENT_FAILED = "payment.failed"
    PAYMENT_VOIDED = "payment.voided"
    REFUND_CREATED = "refund.created"
    REFUND_SUCCEEDED = "refund.succeeded"


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class PaymentData(_Frozen):
    payment_id: str
    merchant_id: str
    amount: Paise
    currency: Literal["INR"]
    status: str
    captured_amount: Paise
    refunded_amount: Paise
    reason: str | None = None


class RefundData(_Frozen):
    refund_id: str
    payment_id: str
    merchant_id: str
    amount: Paise
    currency: Literal["INR"]
    status: str
    payment_status: str


DATA_MODELS: dict[EventType, type[_Frozen]] = {
    EventType.PAYMENT_CREATED: PaymentData,
    EventType.PAYMENT_AUTHORIZED: PaymentData,
    EventType.PAYMENT_CAPTURED: PaymentData,
    EventType.PAYMENT_FAILED: PaymentData,
    EventType.PAYMENT_VOIDED: PaymentData,
    EventType.REFUND_CREATED: RefundData,
    EventType.REFUND_SUCCEEDED: RefundData,
}


class EventEnvelope(_Frozen):
    """What goes on Kafka and, signed, to merchants."""

    event_id: str = Field(pattern=r"^evt_[0-9A-HJKMNP-TV-Z]{26}$")
    event_type: EventType
    version: Literal[1] = 1
    occurred_at: datetime
    data: dict[str, object]
    # Internal: W3C trace context so the dispatcher continues the API's trace. It travels on
    # Kafka and in retry/dead-letter messages but is never sent to merchants (see
    # webhook_dispatcher.deliver._post).
    traceparent: str | None = None

    def typed_data(self) -> PaymentData | RefundData:
        model = DATA_MODELS[self.event_type]
        return model.model_validate(self.data)  # type: ignore[return-value]


def build_event(
    event_id: str, event_type: EventType, occurred_at: datetime, data: PaymentData | RefundData
) -> EventEnvelope:
    expected = DATA_MODELS[event_type]
    if not isinstance(data, expected):
        raise TypeError(f"{event_type} needs {expected.__name__}, got {type(data).__name__}")
    if occurred_at.tzinfo is None:
        raise ValueError("occurred_at must be timezone-aware (UTC)")
    return EventEnvelope(
        event_id=event_id,
        event_type=event_type,
        occurred_at=occurred_at,
        data=data.model_dump(mode="json"),
    )


def parse_event(raw: bytes | str) -> EventEnvelope:
    event = EventEnvelope.model_validate_json(raw)
    event.typed_data()  # validates the payload against the schema for its type
    return event
