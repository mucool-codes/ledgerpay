"""Ledger against payment state: read every payment's facts, then judge them.

Reading is SQL (``load_*``); judging is pure Python (``check_payment``) so every rule can be
unit-tested without a database. The expected numbers come from the same posting rules the
payments API uses (``libs.ledger.posting``, written down in ``docs/ledger.md``), so the two can
never quietly disagree about what a capture or refund should have posted.
"""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from libs.ledger.posting import fee_for, round_half_up_div

from .models import Mismatch, PaymentFacts

# status -> (needs a capture, may have refunds)
_UNCAPTURED = {"created", "authorized", "failed", "voided"}

_FACTS_SQL = text(
    """
SELECT p.id, p.merchant_id, p.status, p.amount, p.captured_amount, p.refunded_amount,
       p.acquirer_ref, p.updated_at,
       COALESCE(l.capture_txns, 0), COALESCE(l.capture_debit, 0), COALESCE(l.refund_credit, 0),
       COALESCE(l.merchant_net, 0), COALESCE(l.fee_net, 0), COALESCE(l.foreign_entries, 0),
       COALESCE(r.total, 0),
       EXISTS (SELECT 1 FROM payments.payment_events ev
               WHERE ev.payment_id = p.id AND ev.to_status = p.status)
FROM payments.payments p
LEFT JOIN (
    SELECT t.payment_id,
           COUNT(DISTINCT t.id) FILTER (WHERE t.kind = 'capture') AS capture_txns,
           SUM(e.amount) FILTER (WHERE t.kind = 'capture'
                AND a.type = 'customer_funds_receivable'
                AND e.direction = 'debit') AS capture_debit,
           SUM(e.amount) FILTER (WHERE t.kind = 'refund'
                AND a.type = 'refunds_payable' AND e.direction = 'credit') AS refund_credit,
           SUM(CASE WHEN e.direction = 'credit' THEN e.amount ELSE -e.amount END)
                FILTER (WHERE a.type = 'merchant_payable') AS merchant_net,
           SUM(CASE WHEN e.direction = 'credit' THEN e.amount ELSE -e.amount END)
                FILTER (WHERE a.type = 'gateway_fee_revenue') AS fee_net,
           COUNT(*) FILTER (WHERE a.type = 'merchant_payable'
                AND a.owner_id IS DISTINCT FROM p2.merchant_id) AS foreign_entries
    FROM payments.ledger_transactions t
    JOIN payments.payments p2 ON p2.id = t.payment_id
    JOIN payments.ledger_entries e ON e.transaction_id = t.id
    JOIN payments.ledger_accounts a ON a.id = e.account_id
    GROUP BY t.payment_id
) l ON l.payment_id = p.id
LEFT JOIN (
    SELECT payment_id, SUM(amount) AS total
    FROM payments.refunds WHERE status <> 'failed' GROUP BY payment_id
) r ON r.payment_id = p.id
ORDER BY p.id
"""
)

_UNBALANCED_SQL = text(
    """
SELECT t.id, t.payment_id,
       COALESCE(SUM(e.amount) FILTER (WHERE e.direction = 'debit'), 0) AS debits,
       COALESCE(SUM(e.amount) FILTER (WHERE e.direction = 'credit'), 0) AS credits,
       COUNT(e.id) AS entries
FROM payments.ledger_transactions t
LEFT JOIN payments.ledger_entries e ON e.transaction_id = t.id
GROUP BY t.id, t.payment_id
HAVING COUNT(e.id) < 2
    OR COALESCE(SUM(e.amount) FILTER (WHERE e.direction = 'debit'), 0)
       <> COALESCE(SUM(e.amount) FILTER (WHERE e.direction = 'credit'), 0)
ORDER BY t.id
"""
)

_TOTALS_SQL = text(
    """
SELECT (SELECT COUNT(*) FROM payments.ledger_transactions),
       COALESCE(SUM(amount) FILTER (WHERE direction = 'debit'), 0),
       COALESCE(SUM(amount) FILTER (WHERE direction = 'credit'), 0)
FROM payments.ledger_entries
"""
)


async def load_payment_facts(conn: AsyncConnection) -> list[PaymentFacts]:
    result = await conn.execute(_FACTS_SQL)
    return [
        PaymentFacts(
            id=r[0],
            merchant_id=r[1],
            status=r[2],
            amount=int(r[3]),
            captured_amount=int(r[4]),
            refunded_amount=int(r[5]),
            acquirer_ref=r[6],
            updated_at=r[7],
            capture_txns=int(r[8]),
            capture_receivable_debit=int(r[9]),
            refund_payable_credit=int(r[10]),
            merchant_net=int(r[11]),
            fee_net=int(r[12]),
            foreign_merchant_entries=int(r[13]),
            refunds_total=int(r[14]),
            history_has_status=bool(r[15]),
        )
        for r in result.all()
    ]


async def load_unbalanced_transactions(conn: AsyncConnection) -> list[Mismatch]:
    """Ledger transactions whose debits differ from credits, or that have under two entries.

    The database refuses these at commit, so this should always be empty. It is checked
    anyway because a trigger that was disabled for a bulk fix, or a restore from a backup,
    would otherwise go unnoticed.
    """
    out: list[Mismatch] = []
    for txn_id, payment_id, debits, credits, entries in (await conn.execute(_UNBALANCED_SQL)).all():
        out.append(
            Mismatch(
                "unbalanced_transaction",
                payment_id,
                f"ledger transaction {txn_id} has {entries} entries, "
                f"debits {debits} and credits {credits}",
                expected=int(debits),
                actual=int(credits),
            )
        )
    return out


async def load_ledger_totals(conn: AsyncConnection) -> tuple[int, int, int]:
    """(transaction count, total debits, total credits) over the whole ledger."""
    row = (await conn.execute(_TOTALS_SQL)).one()
    return int(row[0]), int(row[1]), int(row[2])


def check_totals(debits: int, credits: int) -> list[Mismatch]:
    if debits == credits:
        return []
    return [
        Mismatch(
            "ledger_out_of_balance",
            None,
            f"all ledger entries together: debits {debits} but credits {credits}",
            expected=debits,
            actual=credits,
        )
    ]


def expected_net(captured: int, refunded: int) -> tuple[int, int]:
    """(merchant_payable net, gateway_fee_revenue net) a payment should have in the ledger,
    from the posting rules: fee on the capture, given back pro rata on the running refund total."""
    if captured <= 0:
        return 0, 0
    fee = fee_for(captured)
    fee_back = round_half_up_div(fee * refunded, captured)
    return (captured - fee) - (refunded - fee_back), fee - fee_back


def check_payment(f: PaymentFacts) -> list[Mismatch]:
    """Every rule that ties one payment's row to its ledger entries, refunds and history."""
    out: list[Mismatch] = []

    def bad(kind: str, message: str, expected: str | int | None, actual: str | int | None) -> None:
        out.append(Mismatch(kind, f.id, message, expected, actual))

    if f.capture_txns > 1:
        bad("duplicate_capture", "more than one capture is posted", 1, f.capture_txns)
    if f.capture_receivable_debit != f.captured_amount:
        bad(
            "capture_ledger_mismatch",
            "captured_amount does not match what the ledger captured",
            f.captured_amount,
            f.capture_receivable_debit,
        )
    if f.refund_payable_credit != f.refunded_amount:
        bad(
            "refund_ledger_mismatch",
            "refunded_amount does not match what the ledger refunded",
            f.refunded_amount,
            f.refund_payable_credit,
        )
    if f.refunds_total != f.refunded_amount:
        bad(
            "refund_table_mismatch",
            "refunded_amount does not match the sum of the refunds table",
            f.refunded_amount,
            f.refunds_total,
        )
    exp_merchant, exp_fee = expected_net(f.captured_amount, f.refunded_amount)
    if f.merchant_net != exp_merchant:
        bad(
            "merchant_balance_mismatch",
            "net credited to the merchant differs from the posting rules",
            exp_merchant,
            f.merchant_net,
        )
    if f.fee_net != exp_fee:
        bad(
            "fee_mismatch",
            "net fee revenue differs from the posting rules",
            exp_fee,
            f.fee_net,
        )
    if f.foreign_merchant_entries:
        bad(
            "wrong_merchant_account",
            "ledger entries of this payment hit another merchant's payable account",
            0,
            f.foreign_merchant_entries,
        )

    state_problem = _state_problem(f)
    if state_problem:
        bad("state_inconsistent", state_problem, f.status, None)
    if not f.history_has_status:
        bad(
            "status_history_mismatch",
            "no payment_events row records the current status",
            f.status,
            None,
        )
    return out


def _state_problem(f: PaymentFacts) -> str | None:
    """The status must agree with the amounts: what the state machine allows."""
    if f.status in _UNCAPTURED:
        if f.captured_amount or f.refunded_amount:
            return (
                f"status {f.status} but captured {f.captured_amount}, refunded {f.refunded_amount}"
            )
        return None
    if f.captured_amount <= 0:
        return f"status {f.status} but nothing captured"
    if f.status == "captured" and f.refunded_amount != 0:
        return f"status captured but {f.refunded_amount} already refunded"
    if f.status == "partially_refunded" and not 0 < f.refunded_amount < f.captured_amount:
        return "status partially_refunded but refunded amount is not between 0 and captured"
    if f.status == "refunded" and f.refunded_amount != f.captured_amount:
        return "status refunded but refunded amount is not the whole captured amount"
    return None
