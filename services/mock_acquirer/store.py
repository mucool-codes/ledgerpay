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
]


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
    settled_amount: int | None = None  # None means "same as authorized"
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
class Injection:
    kind: Literal["missing", "wrong_amount", "duplicate"]
    request_id: str
    delta: int = 0


class Store:
    def __init__(self) -> None:
        self.records: dict[str, Authorization] = {}
        self.injections: list[Injection] = []
        self.calls: list[tuple[str, str]] = []  # (request_id, outcome) for every first-seen id

    def reset(self) -> None:
        self.records.clear()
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

    def settlement_csv(self) -> str:
        """One row per approved authorization, with any injected mismatch applied.

        The records themselves are never changed, so the same truth can be rendered cleanly
        again after ``injections`` is cleared.
        """
        rows: dict[str, list[dict[str, str | int]]] = {}
        for rec in self.records.values():
            if rec.final_status != "approved":
                continue
            amount = rec.amount if rec.settled_amount is None else rec.settled_amount
            rows[rec.request_id] = [
                {
                    "acquirer_ref": rec.acquirer_ref or "",
                    "request_id": rec.request_id,
                    "payment_id": rec.payment_id or "",
                    "merchant_id": rec.merchant_id or "",
                    "amount": amount,
                    "currency": rec.currency,
                    "settled_on": time.strftime("%Y-%m-%d", time.gmtime()),
                }
            ]
        for inj in self.injections:
            got = rows.get(inj.request_id)
            if inj.kind == "missing":
                rows.pop(inj.request_id, None)
            elif got and inj.kind == "wrong_amount":
                got[0]["amount"] = int(got[0]["amount"]) + inj.delta
            elif got and inj.kind == "duplicate":
                got.append(dict(got[0]))
        out = io.StringIO()
        writer = csv.DictWriter(out, fieldnames=SETTLEMENT_COLUMNS, lineterminator="\n")
        writer.writeheader()
        for group in rows.values():
            writer.writerows(group)
        return out.getvalue()
