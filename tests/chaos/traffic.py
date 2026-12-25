"""A careful merchant: keeps paying while things break, and never gives up on a request.

Each payment is create, then capture, then (for one in three) a partial refund. Every request
has its own idempotency key and is repeated with the same key until it gets a final answer. That
is what the API asks of its clients, and it is what makes a crash survivable.
"""

from __future__ import annotations

import random
import threading
import time
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

import httpx

FINAL = {200, 201}


@dataclass
class Payment:
    id: str
    amount: int
    refunded: int


@dataclass
class Traffic:
    api: str
    merchants: list[dict[str, str]]
    run: str
    per_second: float
    workers: int = 24
    give_up_after: float = 150.0
    payments: list[Payment] = field(default_factory=list)
    unfinished: list[str] = field(default_factory=list)
    answers: Counter[str] = field(default_factory=Counter)
    repeated_requests: int = 0

    def __post_init__(self) -> None:
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._next = 0
        self._began = 0.0
        self._threads = [
            threading.Thread(target=self._work, name=f"traffic-{i}") for i in range(self.workers)
        ]

    def __enter__(self) -> Traffic:
        self._began = time.monotonic()
        for t in self._threads:
            t.start()
        return self

    def __exit__(self, *_: object) -> None:
        """Start nothing new, but let every payment already begun reach its end."""
        self._stop.set()
        for t in self._threads:
            t.join()

    def _work(self) -> None:
        with httpx.Client(base_url=self.api, timeout=20) as http:
            while not self._stop.is_set():
                with self._lock:
                    n, self._next = self._next, self._next + 1
                if self._stop.wait(max(0.0, self._began + n / self.per_second - time.monotonic())):
                    return
                self._one_payment(http, n)

    def _one_payment(self, http: httpx.Client, n: int) -> None:
        merchant = self.merchants[n % len(self.merchants)]
        amount = 1_000 + (n * 7919) % 90_000
        made = self._until_final(http, "/v1/payments", {"amount": amount}, f"{n}-create", merchant)
        if made is None:
            return
        # A payment the bank had not answered for yet comes back as `created`. The background
        # job settles it; a merchant waits for that before capturing.
        if made["status"] == "created" and not self._wait_authorized(http, made["id"], merchant):
            self._give_up(f"{n}-authorize")
            return
        path = f"/v1/payments/{made['id']}"
        if self._until_final(http, f"{path}/capture", {}, f"{n}-capture", merchant) is None:
            return
        refund = amount // 4 if n % 3 == 0 else 0
        if refund and not self._until_final(
            http, f"{path}/refunds", {"amount": refund}, f"{n}-refund", merchant
        ):
            return
        with self._lock:
            self.payments.append(Payment(made["id"], amount, refund))

    def _until_final(
        self,
        http: httpx.Client,
        path: str,
        body: dict[str, Any],
        key: str,
        merchant: dict[str, str],
    ) -> dict[str, Any] | None:
        headers = {
            "Authorization": f"Bearer {merchant['key']}",
            "Idempotency-Key": f"{self.run}-{key}",
        }
        deadline = time.monotonic() + self.give_up_after
        tries = 0
        while time.monotonic() < deadline:
            tries += 1
            try:
                r = http.post(path, json=body, headers=headers)
                answer = str(r.status_code)
                if r.status_code not in FINAL:
                    answer += " " + r.json()["error"]["code"]
            except (httpx.HTTPError, ValueError) as exc:
                r, answer = None, f"no answer ({type(exc).__name__})"
            with self._lock:
                self.answers[answer] += 1
                self.repeated_requests += tries > 1
            if r is not None and r.status_code in FINAL:
                return dict(r.json())
            time.sleep(random.uniform(0.2, 1.0))  # noqa: S311 - jitter, not security
        self._give_up(key)
        return None

    def _wait_authorized(
        self, http: httpx.Client, payment_id: str, merchant: dict[str, str]
    ) -> bool:
        deadline = time.monotonic() + self.give_up_after
        while time.monotonic() < deadline:
            try:
                r = http.get(
                    f"/v1/payments/{payment_id}",
                    headers={"Authorization": f"Bearer {merchant['key']}"},
                )
                if r.status_code == 200 and r.json()["status"] == "authorized":
                    return True
            except httpx.HTTPError:
                pass
            time.sleep(1)
        return False

    def _give_up(self, what: str) -> None:
        with self._lock:
            self.unfinished.append(what)
