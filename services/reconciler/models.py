"""Plain data shapes shared by the reconciler's checks and its report."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any


@dataclass(frozen=True)
class Mismatch:
    """One thing that is wrong. ``payment_id`` is always filled when a payment is involved."""

    kind: str
    payment_id: str | None
    message: str
    expected: str | int | None = None
    actual: str | int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "payment_id": self.payment_id,
            "message": self.message,
            "expected": self.expected,
            "actual": self.actual,
        }


@dataclass(frozen=True)
class PaymentFacts:
    """Everything the reconciler knows about one payment, read in one snapshot."""

    id: str
    merchant_id: str
    status: str
    amount: int
    captured_amount: int
    refunded_amount: int
    acquirer_ref: str | None
    updated_at: datetime
    # From the ledger (entries joined to this payment's ledger transactions):
    capture_txns: int = 0
    capture_receivable_debit: int = 0  # customer_funds_receivable debits of 'capture' txns
    refund_payable_credit: int = 0  # refunds_payable credits of 'refund' txns
    merchant_net: int = 0  # merchant_payable credits minus debits, all kinds
    fee_net: int = 0  # gateway_fee_revenue credits minus debits, all kinds
    foreign_merchant_entries: int = 0  # merchant_payable entries of some other merchant
    # From the refunds table and the audit history:
    refunds_total: int = 0  # refunds that are not 'failed'
    history_has_status: bool = True  # a payment_events row ends in the current status


@dataclass
class Report:
    """The outcome of one reconciliation run. ``passed`` is the one-word answer."""

    started_at: datetime
    finished_at: datetime
    payments_checked: int
    ledger_transactions_checked: int
    settlement_checked: bool
    settlement_rows: int
    settlement_format: str  # "v2" (has captured_amount), "legacy", or "none"
    payments_skipped_recent: int
    mismatches: list[Mismatch] = field(default_factory=list)

    @property
    def passed(self) -> bool:
        return not self.mismatches

    def counts_by_kind(self) -> dict[str, int]:
        out: dict[str, int] = {}
        for m in self.mismatches:
            out[m.kind] = out.get(m.kind, 0) + 1
        return dict(sorted(out.items()))

    def to_dict(self) -> dict[str, Any]:
        return {
            "result": "pass" if self.passed else "fail",
            "started_at": self.started_at.isoformat(),
            "finished_at": self.finished_at.isoformat(),
            "payments_checked": self.payments_checked,
            "ledger_transactions_checked": self.ledger_transactions_checked,
            "settlement_checked": self.settlement_checked,
            "settlement_rows": self.settlement_rows,
            "settlement_format": self.settlement_format,
            "payments_skipped_recent": self.payments_skipped_recent,
            "mismatch_count": len(self.mismatches),
            "mismatches_by_kind": self.counts_by_kind(),
            "mismatches": [m.to_dict() for m in self.mismatches],
        }
