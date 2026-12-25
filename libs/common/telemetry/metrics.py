"""Every metric Ledgerpay exposes.

Label values must come from a small fixed set: each new combination is a new time series that
Prometheus keeps in memory. So a route is labelled ``/v1/payments/{payment_id}``, never the real
path, and there is no merchant or payment label. Per-payment questions are for logs and traces.
"""

from __future__ import annotations

import os

from prometheus_client import (
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
    start_http_server,
)
from prometheus_client.multiprocess import MultiProcessCollector

# ---------------------------------------------------------------- API
HTTP_REQUESTS = Counter(
    "ledgerpay_http_requests_total", "Requests answered", ["method", "route", "status"]
)
HTTP_LATENCY = Histogram(
    "ledgerpay_http_request_duration_seconds",
    "Time from request received to response sent",
    ["method", "route"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.075, 0.1, 0.15, 0.25, 0.5, 1, 2.5, 5, 10),
)
RATE_LIMITED = Counter(
    "ledgerpay_rate_limit_rejections_total", "Requests refused with 429 by the rate limiter"
)

# ---------------------------------------------------------------- sampled from the database
PAYMENTS = Gauge(
    "ledgerpay_payments",
    "Payments currently in each status",
    ["status"],
    multiprocess_mode="mostrecent",
)
OUTBOX_LAG = Gauge(
    "ledgerpay_outbox_lag_seconds",
    "Age of the oldest unpublished outbox row (0 = none waiting)",
    multiprocess_mode="mostrecent",
)

# ---------------------------------------------------------------- relay
OUTBOX_PUBLISHED = Counter(
    "ledgerpay_outbox_published_total", "Outbox rows published to Kafka", ["event_type"]
)
CONSUMER_LAG = Gauge(
    "ledgerpay_kafka_consumer_lag",
    "Messages on the topic that the consumer group has not finished",
    ["group", "topic"],
)

# ---------------------------------------------------------------- dispatcher
WEBHOOK_ATTEMPTS = Counter(
    "ledgerpay_webhook_attempts_total",
    "Webhook delivery attempts by outcome (succeeded, failed, dead_lettered)",
    ["attempt", "outcome"],
)
WEBHOOK_LATENCY = Histogram(
    "ledgerpay_webhook_attempt_duration_seconds",
    "How long the merchant's server took to answer one attempt",
    buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10),
)

_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"}


def observe_request(method: str, route: str, status: int, seconds: float) -> None:
    method = method if method in _METHODS else "OTHER"  # the client chooses this string
    HTTP_REQUESTS.labels(method, route, str(status)).inc()
    HTTP_LATENCY.labels(method, route).observe(seconds)


def observe_webhook_attempt(attempt: int, outcome: str, latency_ms: int) -> None:
    # Manual re-sends continue the numbering past 7 without limit, so they share one label.
    WEBHOOK_ATTEMPTS.labels(str(attempt) if attempt <= 7 else "8+", outcome).inc()
    WEBHOOK_LATENCY.observe(latency_ms / 1000)


def render_metrics() -> bytes:
    """What /metrics answers. Several worker processes share one port, and each counts only its
    own requests. With PROMETHEUS_MULTIPROC_DIR set they write their numbers to files there, and
    whichever worker answers adds them all up. A gauge that every worker samples from the same
    database (``mostrecent``) shows the latest sample, not a sum."""
    if "PROMETHEUS_MULTIPROC_DIR" not in os.environ:
        return generate_latest()
    registry = CollectorRegistry()
    MultiProcessCollector(registry)  # type: ignore[no-untyped-call]
    return generate_latest(registry)


def serve_metrics(port: int) -> None:
    """Serve /metrics from a daemon thread, for services with no HTTP server. 0 = off."""
    if port:
        start_http_server(port)
