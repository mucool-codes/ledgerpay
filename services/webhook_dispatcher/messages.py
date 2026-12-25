"""Messages on the retry and dead-letter topics (owned by the dispatcher, not merchant-visible)."""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict

from libs.events.schemas import EventEnvelope


class RetryMessage(BaseModel):
    """An event waiting for attempt number ``attempt`` at ``next_attempt_at``."""

    model_config = ConfigDict(frozen=True)

    event: EventEnvelope
    attempt: int
    final_attempt: int
    next_attempt_at: datetime


class DeadLetter(BaseModel):
    model_config = ConfigDict(frozen=True)

    event: EventEnvelope
    attempts: int
    last_response_code: int | None
    dead_lettered_at: datetime
