"""Telemetry library: route labels, trust boundary, what must never be recorded, dashboard."""

from __future__ import annotations

import json
import re
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.trace import SpanKind
from prometheus_client import REGISTRY

import libs.common.telemetry.metrics as metrics
from libs.common.logging import add_trace_id, configure_logging
from libs.common.telemetry.http import TelemetryMiddleware, TracedClient
from libs.common.telemetry.samplers import STATUSES
from libs.common.telemetry.tracing import current_traceparent, resumed_span, tracer
from scripts import show_trace
from services.payments_api import state_machine
from tests.telemetry_support import fresh_spans

TRACE_ID = "0af7651916cd43dd8448eb211c80319c"
TRACEPARENT = f"00-{TRACE_ID}-b7ad6b7169203331-01"
DASHBOARD = Path("infra/grafana/provisioning/dashboards/ledgerpay.json")


def _count(**labels: str) -> float:
    return REGISTRY.get_sample_value("ledgerpay_http_requests_total", labels) or 0


def _app() -> FastAPI:
    app = FastAPI(telemetry={"tracing": False})  # as in the real app

    @app.get("/things/{thing_id}")
    async def thing(thing_id: str) -> dict[str, str]:
        if thing_id == "boom":
            raise RuntimeError("secret detail")
        return {"id": thing_id}

    app.add_middleware(TelemetryMiddleware)
    return app


async def _get(path: str, method: str = "GET", **headers: str) -> int:
    transport = httpx.ASGITransport(app=_app(), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
        return (await c.request(method, path, headers=headers)).status_code


async def test_requests_are_labelled_by_route_template_and_unknown_paths_share_one_label() -> None:
    ok = {"method": "GET", "route": "/things/{thing_id}", "status": "200"}
    missing = {"method": "GET", "route": "unmatched", "status": "404"}
    odd = {"method": "OTHER", "route": "unmatched", "status": "404"}
    before = _count(**ok), _count(**missing), _count(**odd)
    await _get("/things/1")
    await _get("/things/2")
    await _get("/wp-login.php")
    await _get("/.env")
    await _get("/x", method="BREW")
    assert (_count(**ok), _count(**missing), _count(**odd)) == (
        before[0] + 2,
        before[1] + 2,
        before[2] + 1,
    )


async def test_a_crash_counts_as_500_and_marks_the_span() -> None:
    spans = fresh_spans()
    labels = {"method": "GET", "route": "/things/{thing_id}", "status": "500"}
    before = _count(**labels)
    assert await _get("/things/boom") == 500
    assert _count(**labels) == before + 1
    (span,) = spans.get_finished_spans()
    assert span.name == "GET /things/{thing_id}" and not span.status.is_ok


async def test_a_callers_traceparent_is_ignored() -> None:
    spans = fresh_spans()
    await _get("/things/1", traceparent=TRACEPARENT)
    (span,) = spans.get_finished_spans()
    assert span.context and trace.format_trace_id(span.context.trace_id) != TRACE_ID
    assert span.parent is None


async def test_outgoing_calls_record_the_host_only_and_send_no_trace_header() -> None:
    spans = fresh_spans()
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/down":
            raise httpx.ConnectError(f"cannot reach {request.url}")
        return httpx.Response(500)

    async with TracedClient(peer="merchant", transport=httpx.MockTransport(handler)) as c:
        with tracer().start_as_current_span("parent"):
            await c.post("https://shop.test/hook?token=hunter2")
            await c.post("https://203.0.113.9/hook", headers={"Host": "shop.test"})
            with pytest.raises(httpx.ConnectError):
                await c.post("https://shop.test/down?token=hunter2")
    assert all("traceparent" not in r.headers for r in seen)
    calls = [s for s in spans.get_finished_spans() if s.kind is SpanKind.CLIENT]
    assert len(calls) == 3 and all(not s.status.is_ok for s in calls)
    # The dispatcher calls a checked IP; the span still names the merchant's host.
    assert {(s.attributes or {})["server.address"] for s in calls} == {"shop.test"}
    assert "hunter2" not in " ".join(s.to_json() for s in calls)


def test_a_stored_trace_is_resumed_and_a_bad_or_missing_one_starts_fresh() -> None:
    fresh_spans()
    with resumed_span("a", TRACEPARENT, SpanKind.CONSUMER):
        resumed = current_traceparent()
        line = add_trace_id(None, "info", {})
    assert resumed is not None and TRACE_ID in resumed
    assert line["trace_id"] == TRACE_ID
    for bad in (None, "", "garbage", "00-" + "0" * 32 + "-" + "0" * 16 + "-01"):
        with (
            tracer().start_as_current_span("ambient") as ambient,
            resumed_span("b", bad, SpanKind.CONSUMER) as span,
        ):
            assert span.get_span_context().trace_id != ambient.get_span_context().trace_id
    assert current_traceparent() is None
    assert "trace_id" not in add_trace_id(None, "info", {})


def test_manual_resends_share_one_attempt_label() -> None:
    name, labels = "ledgerpay_webhook_attempts_total", {"attempt": "8+", "outcome": "succeeded"}
    before = REGISTRY.get_sample_value(name, labels) or 0
    metrics.observe_webhook_attempt(8, "succeeded", 5)
    metrics.observe_webhook_attempt(900, "succeeded", 5)
    assert REGISTRY.get_sample_value(name, labels) == before + 2


def test_sampled_statuses_are_the_state_machines() -> None:
    assert set(STATUSES) == set(state_machine.STATUSES)


def test_dashboard_only_queries_metrics_that_exist_and_shows_every_one() -> None:
    exposed = set()
    for family in REGISTRY.collect():
        if family.name.startswith("ledgerpay_"):
            suffix = {"counter": ["_total"], "histogram": ["_bucket"], "gauge": [""]}[family.type]
            exposed |= {family.name + s for s in suffix}
    panels = json.loads(DASHBOARD.read_text())["panels"]
    queries = " ".join(t["expr"] for p in panels for t in p.get("targets", []))
    assert set(re.findall(r"ledgerpay_\w+", queries)) == exposed
    assert len({p["id"] for p in panels}) == len(panels)


def test_show_trace_draws_a_tree_and_keeps_orphans() -> None:
    def line(span: str, parent: str | None, service: str, start: int, **attrs: str) -> str:
        doc = {"event": "span", "trace_id": "t1", "span_id": span, "parent_id": parent}
        doc |= {"service": service, "name": span, "start_ns": start, "duration_ms": 1.0}  # type: ignore[dict-item]
        return "svc-1 | " + json.dumps(doc | {"status": "unset", "attributes": attrs})

    lines = [
        line("child", "root", "relay", 2_000_000, payment_id="pay_1"),
        "not json",
        '{"event": "other"}',
        line("root", None, "api", 1_000_000),
        line("orphan", "never-logged", "dispatcher", 3_000_000),
    ]
    traces = show_trace.for_payment(show_trace.read_spans(lines), "pay_1")
    out = show_trace.render(traces["t1"]).splitlines()
    assert [o.split()[-1] for o in out] == ["root", "child", "orphan"]
    assert "  child" in out[1] and out[1].strip().startswith("1.0 ms")
    assert show_trace.for_payment(show_trace.read_spans(lines), "pay_2") == {}


async def test_httpx_does_not_log_webhook_urls(capsys: pytest.CaptureFixture[str]) -> None:
    configure_logging("test")
    transport = httpx.MockTransport(lambda _: httpx.Response(200))
    async with httpx.AsyncClient(transport=transport) as c:
        await c.post("https://shop.test/hook?token=hunter2")
    assert "hunter2" not in capsys.readouterr().out


def test_the_tracer_is_kept_until_the_provider_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    fresh_spans()
    first = tracer()
    assert tracer() is first
    other = TracerProvider()
    monkeypatch.setattr(trace, "get_tracer_provider", lambda: other)
    assert tracer() is not first
    monkeypatch.undo()
    spans = fresh_spans()
    tracer().start_span("after").end()
    assert [s.name for s in spans.get_finished_spans()] == ["after"]
