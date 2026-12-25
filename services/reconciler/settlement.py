"""Our payments against the acquirer's settlement file.

The file is what the bank says happened. Format (agreed with the mock acquirer thread), one
row per approved authorization, keyed by ``request_id`` (which is the ``pay_...`` id, because
payments core uses the payment id as the acquirer request id)::

    acquirer_ref,request_id,payment_id,merchant_id,amount,currency,settled_on,
    captured_amount,refunded_amount,state

``amount`` is the authorized amount. The last three columns are optional: a file without them
is "legacy" and only ``amount`` is compared.
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from datetime import datetime

from .models import Mismatch, PaymentFacts

REQUIRED_COLUMNS = ("acquirer_ref", "request_id", "amount", "currency")

# Payment statuses for which the bank must hold an approved authorization.
APPROVED_STATUSES = {"authorized", "captured", "partially_refunded", "refunded", "voided"}
# Payment status -> the settlement ``state`` that must match it.
EXPECTED_STATE = {s: s for s in APPROVED_STATUSES}


class SettlementFormatError(ValueError):
    """The file is not a settlement file at all (for example a required column is missing)."""


@dataclass(frozen=True)
class SettlementRow:
    line: int
    acquirer_ref: str
    request_id: str
    payment_id: str
    merchant_id: str
    amount: int
    currency: str
    captured_amount: int | None
    refunded_amount: int | None
    state: str | None

    @property
    def key(self) -> str:
        """The id to join on: request_id, falling back to payment_id."""
        return self.request_id or self.payment_id


def _int(value: str) -> int:
    if not value.strip().lstrip("-").isdigit():
        raise ValueError(f"not an integer: {value!r}")
    return int(value)


def parse_settlement(content: str) -> tuple[list[SettlementRow], list[Mismatch], str]:
    """Rows, per-row problems, and the format name ("v2" or "legacy").

    A row with a non-integer amount cannot be compared, so it becomes a ``settlement_bad_row``
    mismatch instead of stopping the run. A missing required column is an error for the whole
    file (``SettlementFormatError``): it is better to fail loudly than to report nothing.
    """
    reader = csv.DictReader(io.StringIO(content))
    columns = set(reader.fieldnames or [])
    missing = [c for c in REQUIRED_COLUMNS if c not in columns]
    if missing:
        raise SettlementFormatError(f"settlement file lacks columns: {', '.join(missing)}")
    v2 = "captured_amount" in columns
    rows: list[SettlementRow] = []
    bad: list[Mismatch] = []
    for line, rec in enumerate(reader, start=2):  # line 1 is the header
        try:
            captured = refunded = None
            if v2:
                captured = _int(rec.get("captured_amount") or "0")
                refunded = _int(rec.get("refunded_amount") or "0")
            rows.append(
                SettlementRow(
                    line=line,
                    acquirer_ref=rec.get("acquirer_ref") or "",
                    request_id=rec.get("request_id") or "",
                    payment_id=rec.get("payment_id") or "",
                    merchant_id=rec.get("merchant_id") or "",
                    amount=_int(rec.get("amount") or ""),
                    currency=rec.get("currency") or "",
                    captured_amount=captured,
                    refunded_amount=refunded,
                    state=(rec.get("state") or None) if v2 else None,
                )
            )
        except ValueError as exc:
            ident = rec.get("request_id") or rec.get("payment_id") or None
            bad.append(Mismatch("settlement_bad_row", ident, f"line {line}: {exc}"))
    return rows, bad, "v2" if v2 else "legacy"


def compare_settlement(
    rows: list[SettlementRow],
    payments: list[PaymentFacts],
    *,
    recent_after: datetime,
) -> tuple[list[Mismatch], int]:
    """Compare the bank's rows with our payments. Returns (mismatches, payments skipped).

    Payments touched after ``recent_after`` are skipped, because the file may have been cut
    before they happened. A skipped payment is counted in the report, never silently ignored.
    """
    by_id = {p.id: p for p in payments}
    grouped: dict[str, list[SettlementRow]] = {}
    for row in rows:
        grouped.setdefault(row.key, []).append(row)

    out: list[Mismatch] = []
    skipped = 0

    for key, group in grouped.items():
        payment = by_id.get(key)
        if payment is None:
            out.append(
                Mismatch(
                    "settlement_unknown_payment",
                    key or None,
                    f"settlement line {group[0].line} names a payment we do not have",
                    expected=None,
                    actual=group[0].amount,
                )
            )
            continue
        if payment.updated_at > recent_after:
            continue  # counted below with the other skipped payments
        if len(group) > 1:
            out.append(
                Mismatch(
                    "settlement_duplicate",
                    payment.id,
                    f"settlement lists this payment {len(group)} times "
                    f"(lines {', '.join(str(r.line) for r in group)})",
                    expected=1,
                    actual=len(group),
                )
            )
        out.extend(_compare_row(group[0], payment))

    for payment in payments:
        if payment.updated_at > recent_after:
            skipped += 1
            continue
        if payment.id in grouped:
            if payment.status not in APPROVED_STATUSES:
                out.append(
                    Mismatch(
                        "settlement_unexpected_row",
                        payment.id,
                        f"the bank approved this payment but our status is {payment.status}",
                        expected=payment.status,
                        actual="approved",
                    )
                )
        elif payment.status in APPROVED_STATUSES:
            out.append(
                Mismatch(
                    "settlement_missing",
                    payment.id,
                    f"payment is {payment.status} but the bank's file has no row for it",
                    expected=payment.amount,
                    actual=None,
                )
            )
    return out, skipped


def _compare_row(row: SettlementRow, p: PaymentFacts) -> list[Mismatch]:
    out: list[Mismatch] = []

    def bad(kind: str, message: str, expected: str | int | None, actual: str | int | None) -> None:
        out.append(Mismatch(kind, p.id, f"settlement line {row.line}: {message}", expected, actual))

    if row.captured_amount is None:  # legacy file: only "amount", which may be either figure
        if row.amount not in {p.amount, p.captured_amount}:
            bad("settlement_wrong_amount", "amount differs", p.amount, row.amount)
    else:
        if row.amount != p.amount:
            bad("settlement_wrong_amount", "authorized amount differs", p.amount, row.amount)
        if row.captured_amount != p.captured_amount:
            bad(
                "settlement_wrong_amount",
                "captured amount differs",
                p.captured_amount,
                row.captured_amount,
            )
        if (row.refunded_amount or 0) != p.refunded_amount:
            bad(
                "settlement_wrong_amount",
                "refunded amount differs",
                p.refunded_amount,
                row.refunded_amount,
            )
        expected_state = EXPECTED_STATE.get(p.status)
        if row.state and expected_state and row.state != expected_state:
            bad("settlement_state_mismatch", "state differs", expected_state, row.state)
    if row.currency != "INR":
        bad("settlement_currency_mismatch", "currency differs", "INR", row.currency)
    if p.acquirer_ref and row.acquirer_ref and row.acquirer_ref != p.acquirer_ref:
        bad("settlement_ref_mismatch", "acquirer_ref differs", p.acquirer_ref, row.acquirer_ref)
    if row.merchant_id and row.merchant_id != p.merchant_id:
        bad("settlement_merchant_mismatch", "merchant differs", p.merchant_id, row.merchant_id)
    return out
