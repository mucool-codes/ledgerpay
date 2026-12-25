"""Prove that webhooks for the seeded merchants arrive in the running Compose stack.

For each seeded merchant: create and capture a payment through the public API, then wait until
that merchant's receiver has applied exactly the expected events, in order. Standard library
only, so it runs on a bare CI machine: ``python3 scripts/check_webhook_delivery.py``.
"""

from __future__ import annotations

import json
import sys
import time
import urllib.request
import uuid
from typing import Any

API = "http://localhost:8000"
# (name, public development API key from scripts/seed.py, receiver's published port)
MERCHANTS = [
    ("A", "lp_test_dev_merchant_a_key", "http://localhost:8091"),
    ("B", "lp_test_dev_merchant_b_key", "http://localhost:8092"),
]
EXPECTED = ["payment.created", "payment.authorized", "payment.captured"]
WAIT_SECONDS = 90


def call(url: str, body: dict[str, Any] | None = None, api_key: str = "") -> Any:
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
        headers["Idempotency-Key"] = f"check-{uuid.uuid4()}"
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, headers=headers)  # noqa: S310 - fixed localhost URLs
    with urllib.request.urlopen(req, timeout=15) as resp:  # noqa: S310
        return json.load(resp)


def check(name: str, api_key: str, receiver: str) -> bool:
    payment = call(f"{API}/v1/payments", {"amount": 50_000}, api_key)["id"]
    call(f"{API}/v1/payments/{payment}/capture", {}, api_key)
    deadline = time.monotonic() + WAIT_SECONDS
    got: list[str] = []
    while time.monotonic() < deadline:
        effects = call(f"{receiver}/control/effects")
        got = [e["event_type"] for e in effects if e["payment_id"] == payment]
        if len(got) >= len(EXPECTED):
            break
        time.sleep(1)
    ok = got == EXPECTED
    print(f"{'ok' if ok else 'FAILED'}: merchant {name}, {payment}: received {got}")
    if not ok:
        print(f"  receiver summary: {call(f'{receiver}/control/summary')}")
    return ok


def main() -> int:
    results = [check(*m) for m in MERCHANTS]
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
