"""HTTP in (ASGI middleware) and HTTP out (httpx client)."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx
from opentelemetry import trace
from opentelemetry.trace import SpanKind
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from libs.common.telemetry import metrics
from libs.common.telemetry.tracing import fail, resumed_span, tracer

# Called every few seconds by machines; tracing them would bury the real traces.
_UNTRACED = {"/healthz", "/readyz", "/metrics"}
CLIENT_CLOSED = 499  # nginx's convention: the caller hung up before we answered


class TelemetryMiddleware:
    """One server span, one counter tick and one latency observation per request.

    Add it last, so it is the outermost middleware and its timing includes all the others. A
    ``traceparent`` sent by the caller is ignored on purpose: callers are outside our trust
    boundary, and honouring it would let them choose our trace ids and force sampling.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        status = 500  # what the client gets if the app raises before answering
        request_id = ""

        async def observe(message: Message) -> None:
            nonlocal status, request_id
            if message["type"] == "http.response.start":
                status = message["status"]
                for k, v in message.get("headers", []):
                    if k.lower() == b"x-request-id":
                        request_id = v.decode("latin-1")
            await send(message)

        started = time.perf_counter()
        try:
            if scope["path"] in _UNTRACED:
                await self.app(scope, receive, observe)
                return
            with resumed_span("http.request", None, SpanKind.SERVER) as span:
                try:
                    await self.app(scope, receive, observe)
                except asyncio.CancelledError:
                    status = CLIENT_CLOSED
                    raise
                finally:
                    span.update_name(f"{scope['method']} {_route(scope)}")
                    span.set_attribute("http.response.status_code", status)
                    span.set_attribute("request_id", request_id)
                    if status >= 500:
                        fail(span, f"http {status}")
        finally:
            metrics.observe_request(
                scope["method"], _route(scope), status, time.perf_counter() - started
            )


def _route(scope: Scope) -> str:
    """The route template. The router leaves it in the scope once it has matched; anything else
    (scanners probing random URLs) shares one label."""
    return getattr(scope.get("route"), "path", None) or "unmatched"


class TracedClient(httpx.AsyncClient):
    """httpx client that wraps each call in a span when there is a trace to belong to.

    Only host and method are recorded, because a merchant may put a token in the webhook URL.
    No ``traceparent`` is sent out: the bank and the merchants are other companies.
    """

    def __init__(self, *, peer: str, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._peer = peer

    async def send(self, request: httpx.Request, **kwargs: Any) -> httpx.Response:
        if not trace.get_current_span().is_recording():
            return await super().send(request, **kwargs)
        with tracer().start_as_current_span(
            f"{self._peer} {request.method}",
            kind=SpanKind.CLIENT,
            # The dispatcher connects to an address it has already checked, so its URL holds an
            # IP. The Host header has the name in both cases.
            attributes={"server.address": request.headers.get("host", request.url.host)},
            # The exception text can contain the full URL, so record only its type.
            record_exception=False,
            set_status_on_exception=False,
        ) as span:
            try:
                response = await super().send(request, **kwargs)
            except Exception as exc:
                fail(span, type(exc).__name__)
                raise
            span.set_attribute("http.response.status_code", response.status_code)
            if response.status_code >= 400:
                fail(span, f"http {response.status_code}")
            return response
