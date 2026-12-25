"""Client for the mock acquirer's HTTP contract.

POST /v1/authorize        header X-Acquirer-Request-Id, body {amount, currency}
GET  /v1/authorizations/{request_id}
Both answer {"request_id", "status": "approved"|"declined"|"pending", "acquirer_ref", "reason"}.
The acquirer is idempotent on the request id, so every retry reuses the payment's id.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal, Protocol

import httpx

from libs.common.telemetry.http import TracedClient


class AcquirerUnavailable(Exception):
    """Timeout, connection failure or a 5xx: we do not know what the bank decided."""


class AcquirerRejected(Exception):
    """The bank understood a capture, refund or void report and refused it (404, 409, 422)."""


@dataclass(frozen=True)
class AcquirerResult:
    status: Literal["approved", "declined", "pending"]
    acquirer_ref: str | None = None
    reason: str | None = None


class Acquirer(Protocol):
    async def authorize(
        self,
        request_id: str,
        amount: int,
        currency: str,
        payment_id: str | None = None,
        merchant_id: str | None = None,
    ) -> AcquirerResult: ...

    async def report(
        self, kind: Literal["capture", "refund", "void"], request_id: str, body: dict[str, object]
    ) -> None:
        """Tell the bank about money that moved, after our commit. ``request_id`` is new per
        action and reused on retry; the bank is idempotent on it."""
        ...

    async def lookup(self, request_id: str) -> AcquirerResult | None:
        """The acquirer's current answer for a request id, or None if it never saw it."""
        ...


def _parse(body: dict[str, object]) -> AcquirerResult:
    status = body.get("status")
    if status not in ("approved", "declined", "pending"):
        raise AcquirerUnavailable(f"unexpected acquirer status {status!r}")
    ref, reason = body.get("acquirer_ref"), body.get("reason")
    return AcquirerResult(
        status,
        str(ref) if ref is not None else None,
        str(reason) if reason is not None else None,
    )


class HttpAcquirer:
    def __init__(self, base_url: str, timeout: float, attempts: int = 2) -> None:
        self._client: httpx.AsyncClient = TracedClient(
            peer="acquirer", base_url=base_url, timeout=timeout
        )
        self._attempts = max(1, attempts)

    async def aclose(self) -> None:
        await self._client.aclose()

    async def authorize(
        self,
        request_id: str,
        amount: int,
        currency: str,
        payment_id: str | None = None,
        merchant_id: str | None = None,
    ) -> AcquirerResult:
        last: Exception | None = None
        body: dict[str, object] = {"amount": amount, "currency": currency}
        if payment_id:
            body["payment_id"] = payment_id
        if merchant_id:
            body["merchant_id"] = merchant_id
        for _ in range(self._attempts):
            try:
                resp = await self._client.post(
                    "/v1/authorize",
                    headers={"X-Acquirer-Request-Id": request_id},
                    json=body,
                )
            except httpx.HTTPError as exc:  # timeout, refused, reset
                last = exc
                continue
            if resp.status_code >= 500:
                last = AcquirerUnavailable(f"acquirer answered {resp.status_code}")
                continue
            if resp.status_code != 200:
                raise AcquirerUnavailable(f"acquirer answered {resp.status_code}")
            return _parse(resp.json())
        raise AcquirerUnavailable(f"acquirer unreachable: {type(last).__name__}") from last

    async def report(
        self, kind: Literal["capture", "refund", "void"], request_id: str, body: dict[str, object]
    ) -> None:
        path = {"capture": "/v1/captures", "refund": "/v1/refunds", "void": "/v1/voids"}[kind]
        last: Exception | None = None
        for _ in range(self._attempts):
            try:
                resp = await self._client.post(
                    path, headers={"X-Acquirer-Request-Id": request_id}, json=body
                )
            except httpx.HTTPError as exc:
                last = exc
                continue
            if resp.status_code >= 500:
                last = AcquirerUnavailable(f"acquirer answered {resp.status_code}")
                continue
            if resp.status_code != 200:
                raise AcquirerRejected(f"acquirer refused {kind}: {resp.status_code}")
            return
        raise AcquirerUnavailable(f"acquirer unreachable: {type(last).__name__}") from last

    async def lookup(self, request_id: str) -> AcquirerResult | None:
        try:
            resp = await self._client.get(f"/v1/authorizations/{request_id}")
        except httpx.HTTPError as exc:
            raise AcquirerUnavailable(f"acquirer unreachable: {type(exc).__name__}") from exc
        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            raise AcquirerUnavailable(f"acquirer answered {resp.status_code}")
        return _parse(resp.json())
