"""One span per SQL statement, but only inside a trace.

Loops that poll the database (relay, resolver, samplers) run outside any span, so they produce
nothing. The statement text is not recorded, only its verb: enough to see where time goes.
"""

from __future__ import annotations

from typing import Any

from opentelemetry import trace
from opentelemetry.trace import SpanKind
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncEngine

from libs.common.telemetry.tracing import fail, tracer

_KEY = "ledgerpay_span"


def trace_engine(engine: AsyncEngine) -> None:
    sync = engine.sync_engine

    @event.listens_for(sync, "before_cursor_execute")
    def _before(
        _conn: Any, _cur: Any, statement: str, _params: Any, context: Any, _many: bool
    ) -> None:
        if context is None or not trace.get_current_span().is_recording():
            return
        verb = (statement.split(None, 1) or ["SQL"])[0].upper()
        span = tracer().start_span(
            f"db {verb}", kind=SpanKind.CLIENT, attributes={"db.system.name": "postgresql"}
        )
        setattr(context, _KEY, span)

    @event.listens_for(sync, "after_cursor_execute")
    def _after(
        _conn: Any, _cur: Any, _statement: str, _params: Any, context: Any, _many: bool
    ) -> None:
        span = getattr(context, _KEY, None)
        if span is not None:
            span.end()

    @event.listens_for(sync, "handle_error")
    def _error(error: Any) -> None:
        span = getattr(error.execution_context, _KEY, None)
        if span is not None:
            # Only the type: the message can contain row values.
            fail(span, type(error.original_exception).__name__)
            span.end()
