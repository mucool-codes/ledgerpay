"""Pure posting rules (no database): what legs a capture or refund produces.

The rules are written in ``docs/ledger.md``; the numbers in that file are pinned by
``tests/unit/test_ledger_posting.py``. Money is integer paise throughout.
"""

from __future__ import annotations

from typing import Literal, NamedTuple

Direction = Literal["debit", "credit"]

FEE_BPS = 200  # 2.00%


class UnbalancedPosting(ValueError):
    """Debits and credits of a transaction differ, or there are fewer than two legs."""


class Leg(NamedTuple):
    account: str  # an account *type*, e.g. "merchant_payable"; the store resolves the id
    direction: Direction
    amount: int


def round_half_up_div(numerator: int, denominator: int) -> int:
    """``numerator / denominator`` rounded half up, using integers only."""
    return (2 * numerator + denominator) // (2 * denominator)


def fee_for(amount: int, bps: int = FEE_BPS) -> int:
    return round_half_up_div(amount * bps, 10_000)


def assert_balanced(legs: list[Leg]) -> None:
    """The check libs/ledger runs before insert (the database re-checks at commit)."""
    if len(legs) < 2:
        raise UnbalancedPosting(f"a transaction needs at least 2 legs, got {len(legs)}")
    if any(leg.amount <= 0 for leg in legs):
        raise UnbalancedPosting("every leg must be a positive number of paise")
    debits = sum(leg.amount for leg in legs if leg.direction == "debit")
    credits = sum(leg.amount for leg in legs if leg.direction == "credit")
    if debits != credits:
        raise UnbalancedPosting(f"debits {debits} != credits {credits}")


def _legs(*legs: Leg) -> list[Leg]:
    kept = [leg for leg in legs if leg.amount > 0]  # a 0 paise leg is left out
    assert_balanced(kept)
    return kept


def capture_legs(amount: int) -> list[Leg]:
    if amount <= 0:
        raise ValueError("capture amount must be positive")
    fee = fee_for(amount)
    return _legs(
        Leg("customer_funds_receivable", "debit", amount),
        Leg("merchant_payable", "credit", amount - fee),
        Leg("gateway_fee_revenue", "credit", fee),
    )


def refund_legs(captured: int, refunded_before: int, amount: int) -> list[Leg]:
    """Legs for refunding ``amount`` of a payment that captured ``captured`` and has already
    refunded ``refunded_before``. The fee comes back pro rata on the running total."""
    if amount <= 0:
        raise ValueError("refund amount must be positive")
    if refunded_before < 0 or refunded_before + amount > captured:
        raise ValueError("refund would exceed the captured amount")
    fee_total = fee_for(captured)
    after = round_half_up_div(fee_total * (refunded_before + amount), captured)
    before = round_half_up_div(fee_total * refunded_before, captured)
    fee_back = after - before
    return _legs(
        Leg("merchant_payable", "debit", amount - fee_back),
        Leg("gateway_fee_revenue", "debit", fee_back),
        Leg("refunds_payable", "credit", amount),
    )
