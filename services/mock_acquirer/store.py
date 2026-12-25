"""In-memory authorization records and the settlement file.

Memory only on purpose: the mock bank has no database (spec: "talks to: none"). A restart
forgets everything, which is fine for a test double and is documented in the journal.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import time
from dataclasses import dataclass, field
from typing import Literal

from libs.common.ids import new_ulid

Status = Literal["approved", "declined", "pending"]

DECLINE_REASONS = ("insufficient_funds", "do_not_honor", "card_declined")

SETTLEMENT_COLUMNS = [
    "acquirer_ref",
    "request_id",
    "payment_id",
    "merchant_id",
    "amount",
    "currency",
    "settled_on",
    "captured_amount",
    "refunded_amount",
    "state",
]

OpKind = Literal["capture", "refund", "void"]


def request_hash(amount: int, currency: str) -> str:
    """Hash of what the request means. Used to refuse an id reused for a different request."""
    return hashlib.sha256(json.dumps([amount, currency]).encode()).hexdigest()


@dataclass
class Authorization:
    request_id: str
    request_hash: str
    amount: int
    currency: str
    final_status: Literal["approved", "declined"]
    acquirer_ref: str | None
    reason: str | None
    # Until this monotonic time the result is still "pending" for lookups.
    ready_at: float
    payment_id: str | None = None
    merchant_id: str | None = None
    captured: int = 0
    refunded: int = 0
    voided: bool = False
    created_at: float = field(default_factory=time.monotonic)

    def view(self, now: float | None = None) -> dict[str, str | None]:
        now = time.monotonic() if now is None else now
        if now < self.ready_at:
            return {
                "request_id": self.request_id,
                "status": "pending",
                "acquirer_ref": None,
                "reason": None,
            }
        return {
            "request_id": self.request_id,
            "status": self.final_status,
            "acquirer_ref": self.acquirer_ref,
            "reason": self.reason,
        }


@dataclass
class Operation:
    """A capture, refund or void reported by the payments side, idempotent by request id."""

    request_id: str
    kind: OpKind
    authorization_request_id: str
    amount: int
    currency: str
    acquirer_ref: str
    payment_id: str | None
    merchant_id: str | None

    def view(self) -> dict[str, str | int]:
        status = {"capture": "captured", "refund": "refunded", "void": "voided"}[self.kind]
        return {
            "request_id": self.request_id,
            "status": status,
            "acquirer_ref": self.acquirer_ref,
            "amount": self.amount,
        }


class OperationError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


@dataclass
class Injection:
    kind: Literal["missing", "wrong_amount", "duplicate"]
    request_id: str
    delta: int = 0


class Store:
    def __init__(self) -> None:
        self.records: dict[str, Authorization] = {}
        self.operations: dict[str, Operation] = {}
        self.injections: list[Injection] = []
        self.calls: list[tuple[str, str]] = []  # (request_id, outcome) for every first-seen id

    def reset(self) -> None:
        self.records.clear()
        self.operations.clear()
        self.injections.clear()
        self.calls.clear()

    def make_record(
        self,
        request_id: str,
        amount: int,
        currency: str,
        approved: bool,
        reason: str | None,
        ready_at: float,
        payment_id: str | None,
        merchant_id: str | None,
    ) -> Authorization:
        rec = Authorization(
            request_id=request_id,
            request_hash=request_hash(amount, currency),
            amount=amount,
            currency=currency,
            final_status="approved" if approved else "declined",
            acquirer_ref=f"acq_{new_ulid()}" if approved else None,
            reason=reason,
            ready_at=ready_at,
            payment_id=payment_id,
            merchant_id=merchant_id,
        )
        self.records[request_id] = rec
        return rec

    def apply_operation(
        self,
        request_id: str,
        kind: OpKind,
        authorization_request_id: str,
        amount: int,
        payment_id: str | None,
        merchant_id: str | None,
    ) -> Operation:
        """Record a capture, refund or void; the same id and body returns the first result.

        Rules: captures add up to at most the authorized amount; refunds add up to at most the
        captured amount; a void is refused once anything is captured.
        """
        existing = self.operations.get(request_id)
        if existing:
            same = (existing.kind, existing.authorization_request_id) == (
                kind,
                authorization_request_id,
            ) and (kind == "void" or existing.amount == amount)
            if not same:
                raise OperationError(422, "request id reused with a different request")
            return existing
        auth = self.records.get(authorization_request_id)
        if auth is None:
            raise OperationError(404, "unknown authorization")
        if auth.final_status != "approved" or time.monotonic() < auth.ready_at:
            raise OperationError(409, "authorization is not approved")
        if auth.voided:
            raise OperationError(409, "authorization was voided")
        if kind == "capture":
            if auth.captured + amount > auth.amount:
                raise OperationError(422, "captures would exceed the authorized amount")
            auth.captured += amount
        elif kind == "refund":
            if auth.refunded + amount > auth.captured:
                raise OperationError(422, "refunds would exceed the captured amount")
            auth.refunded += amount
        else:
            if auth.captured:
                raise OperationError(409, "cannot void after a capture")
            auth.voided = True
            amount = auth.amount
        op = Operation(
            request_id=request_id,
            kind=kind,
            authorization_request_id=authorization_request_id,
            amount=amount,
            currency=auth.currency,
            acquirer_ref=f"acq_{new_ulid()}",
            payment_id=payment_id or auth.payment_id,
            merchant_id=merchant_id or auth.merchant_id,
        )
        self.operations[request_id] = op
        return op

    def settlement_csv(self) -> str:
        """One row per approved authorization, with any injected mismatch applied.

        ``amount`` is the authorized amount; ``captured_amount`` and ``refunded_amount`` come
        from the capture and refund calls. Declined authorizations have no row. The records are
        never changed by an injection, so clearing ``injections`` renders the honest file again.
        """
        today = time.strftime("%Y-%m-%d", time.gmtime())
        rows: dict[str, list[dict[str, str | int]]] = {}
        for rec in self.records.values():
            if rec.final_status != "approved":
                continue
            if rec.voided:
                state = "voided"
            elif rec.captured == 0:
                state = "authorized"
            elif rec.refunded == 0:
                state = "captured"
            elif rec.refunded < rec.captured:
                state = "partially_refunded"
            else:
                state = "refunded"
            rows[rec.request_id] = [
                {
                    "acquirer_ref": rec.acquirer_ref or "",
                    "request_id": rec.request_id,
                    "payment_id": rec.payment_id or "",
                    "merchant_id": rec.merchant_id or "",
                    "amount": rec.amount,
                    "currency": rec.currency,
                    "settled_on": today,
                    "captured_amount": rec.captured,
                    "refunded_amount": rec.refunded,
                    "state": state,
                }
            ]
        for inj in self.injections:
            got = rows.get(inj.request_id)
            if inj.kind == "missing":
                rows.pop(inj.request_id, None)
            elif got and inj.kind == "wrong_amount":
                field_name = "captured_amount" if got[0]["captured_amount"] else "amount"
                got[0][field_name] = int(got[0][field_name]) + inj.delta
            elif got and inj.kind == "duplicate":
                got.append(dict(got[0]))
        out = io.StringIO()
        writer = csv.DictWriter(out, fieldnames=SETTLEMENT_COLUMNS, lineterminator="\n")
        writer.writeheader()
        for group in rows.values():
            writer.writerows(group)
        return out.getvalue()
