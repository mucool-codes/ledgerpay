"""OpenTelemetry set-up and the helpers that carry a trace across process boundaries.

Inside one process OpenTelemetry follows ``await`` by itself. Between the API, the relay and the
dispatcher it cannot, so ``current_traceparent`` turns the current span into a string that is
stored with the work, and ``resumed_span`` / ``start_resumed`` continue from that string.

There is no trace viewer in this project. With ``LEDGERPAY_TRACE_EXPORT=log`` each finished span
is one JSON log line, and ``scripts/show_trace.py`` rebuilds the tree from the logs (ADR 010).
"""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from contextlib import contextmanager

from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter, SpanExportResult
from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased
from opentelemetry.trace import Span, SpanKind, Status, StatusCode
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from opentelemetry.util.types import AttributeValue

from libs.common.logging import get_logger

_W3C = TraceContextTextMapPropagator()
_provider: TracerProvider | None = None
_cached: tuple[object, trace.Tracer] | None = None


def tracer() -> trace.Tracer:
    """The project's tracer. Building one costs more than starting a span, and this is called for
    every span, so it is kept until the provider changes (start-up, or a test's own provider)."""
    global _cached
    provider = trace.get_tracer_provider()
    if _cached is None or _cached[0] is not provider:
        _cached = (provider, provider.get_tracer("ledgerpay"))
    return _cached[1]


class LogSpanExporter(SpanExporter):
    """Write each finished span as one structured log line."""

    def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
        log = get_logger("trace")
        for s in spans:
            ctx = s.context
            if ctx is None or s.start_time is None or s.end_time is None:
                continue
            log.info(
                "span",
                service=s.resource.attributes.get("service.name"),
                trace_id=trace.format_trace_id(ctx.trace_id),
                span_id=trace.format_span_id(ctx.span_id),
                parent_id=trace.format_span_id(s.parent.span_id) if s.parent else None,
                name=s.name,
                start_ns=s.start_time,
                duration_ms=round((s.end_time - s.start_time) / 1e6, 3),
                status=s.status.status_code.name.lower(),
                attributes=dict(s.attributes or {}),
            )
        return SpanExportResult.SUCCESS


def configure_tracing(service: str, export: str = "none", sample_ratio: float = 1.0) -> None:
    """Call once at process start. With ``export="none"`` nothing is installed, and every helper
    here becomes a cheap no-op (OpenTelemetry's default tracer records nothing)."""
    global _provider
    if export == "none":
        return
    _provider = TracerProvider(
        resource=Resource.create({"service.name": service}),
        # ParentBased: the first service decides, the others follow, so a trace is either
        # complete or absent, never missing its middle.
        sampler=ParentBased(TraceIdRatioBased(sample_ratio)),
    )
    _provider.add_span_processor(BatchSpanProcessor(LogSpanExporter()))
    trace.set_tracer_provider(_provider)


def shutdown_tracing() -> None:
    """Flush spans still in the batch; without this a stopping service loses its last ones."""
    if _provider is not None:
        _provider.shutdown()


def traceparent_of(span: Span) -> str | None:
    carrier: dict[str, str] = {}
    _W3C.inject(carrier, trace.set_span_in_context(span, Context()))
    return carrier.get("traceparent")


def current_traceparent() -> str | None:
    """The current span as a W3C string, or None when nothing is being traced."""
    return traceparent_of(trace.get_current_span())


def _parent(traceparent: str | None) -> Context:
    # An empty Context, not the ambient one: with no stored parent this must be a new trace.
    # A malformed string is ignored by the propagator, which has the same effect.
    return _W3C.extract({"traceparent": traceparent} if traceparent else {}, Context())


def start_resumed(
    name: str, traceparent: str | None, kind: SpanKind, **attributes: AttributeValue
) -> Span:
    """A span that continues a stored trace. The caller must end it."""
    return tracer().start_span(name, context=_parent(traceparent), kind=kind, attributes=attributes)


@contextmanager
def resumed_span(
    name: str, traceparent: str | None, kind: SpanKind, **attributes: AttributeValue
) -> Iterator[Span]:
    """Continue a stored trace for the length of a ``with`` block."""
    with trace.use_span(
        start_resumed(name, traceparent, kind, **attributes), end_on_exit=True
    ) as span:
        yield span


def fail(span: Span, reason: str) -> None:
    span.set_status(Status(StatusCode.ERROR, reason))
