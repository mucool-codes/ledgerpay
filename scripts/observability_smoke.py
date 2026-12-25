"""Drive one payment through a running stack and check that it can be observed.

Uses only the standard library, so it runs on a bare machine. It creates a merchant whose webhook
is the test merchant, makes and captures a payment, waits for the webhooks, then checks that
Prometheus scrapes every service, that every dashboard query is valid, and that Grafana has
loaded the dashboard. Prints the payment id as the last line, for scripts/show_trace.py.
Run through infra/check_observability.sh.
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

API = os.environ.get("API_URL", "http://localhost:8000")
MERCHANT = os.environ.get("MERCHANT_URL", "http://localhost:8091")
# The test merchant's address as the dispatcher sees it.
HOOK = os.environ.get("HOOK_URL", "http://test-merchant:8091/webhook")
PROMETHEUS = os.environ.get("PROMETHEUS_URL", "http://localhost:9090")
GRAFANA = os.environ.get("GRAFANA_URL", "http://localhost:3000")  # empty = skip
ADMIN_KEY = os.environ.get("LEDGERPAY_ADMIN_API_KEY", "dev-admin-key-change-me")
DASHBOARD = Path("infra/grafana/provisioning/dashboards/ledgerpay.json")


def call(method: str, url: str, body: Any = None, key: str | None = None) -> Any:
    headers = {"Content-Type": "application/json", "Idempotency-Key": uuid.uuid4().hex}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data, headers, method=method)  # noqa: S310
    with urllib.request.urlopen(req, timeout=15) as resp:  # noqa: S310
        return json.loads(resp.read() or b"null")


def query(expr: str) -> list[Any]:
    url = f"{PROMETHEUS}/api/v1/query?" + urllib.parse.urlencode({"query": expr})
    return list(call("GET", url)["data"]["result"])  # an invalid query answers 400 and raises


def wait_for(what: str, ready: Callable[[], bool], seconds: float = 60) -> None:
    deadline = time.monotonic() + seconds
    while not ready():
        if time.monotonic() > deadline:
            sys.exit(f"gave up waiting for: {what}")
        time.sleep(1)
    print(f"ok: {what}")


def main() -> None:
    merchant = call(
        "POST", f"{API}/v1/merchants", {"name": "Smoke", "webhook_url": HOOK}, ADMIN_KEY
    )
    key = call("POST", f"{API}/v1/merchants/{merchant['id']}/api_keys", {"mode": "test"}, ADMIN_KEY)
    call("POST", f"{MERCHANT}/control/reset")
    call("PUT", f"{MERCHANT}/control/secret", {"secret": merchant["webhook_secret"]})
    payment = call("POST", f"{API}/v1/payments", {"amount": 50_000}, key["key"])
    call("POST", f"{API}/v1/payments/{payment['id']}/capture", {}, key["key"])

    def delivered() -> bool:
        return int(call("GET", f"{MERCHANT}/control/summary")["effects"]) >= 3

    wait_for("merchant received created, authorized and captured", delivered)
    wait_for("Prometheus scrapes all three services", lambda: len(query("up == 1")) == 3)
    wait_for(
        "lag and payment gauges have values",
        lambda: all(
            query(f"{m} >= 0")
            for m in (
                "ledgerpay_outbox_lag_seconds",
                "ledgerpay_kafka_consumer_lag",
                'ledgerpay_payments{status="captured"}',
            )
        ),
    )
    exprs = [
        t["expr"] for p in json.loads(DASHBOARD.read_text())["panels"] for t in p.get("targets", [])
    ]
    for expr in exprs:
        query(expr.replace("$__rate_interval", "1m"))
    print(f"ok: all {len(exprs)} dashboard queries are valid")
    if GRAFANA:
        wait_for(
            "Grafana loaded the dashboard",
            lambda: bool(call("GET", f"{GRAFANA}/api/search?query=Ledgerpay&type=dash-db")),
        )
    print(payment["id"])


if __name__ == "__main__":
    main()
