"""Posting rules from docs/ledger.md, pinned with exact numbers."""

from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st

from libs.ledger.posting import (
    FEE_BPS,
    Leg,
    UnbalancedPosting,
    assert_balanced,
    capture_legs,
    fee_for,
    refund_legs,
)


def _by(legs: list[Leg]) -> dict[tuple[str, str], int]:
    return {(leg.account, leg.direction): leg.amount for leg in legs}


def test_spec_example_capture_of_rs_500() -> None:
    legs = capture_legs(50_000)
    assert _by(legs) == {
        ("customer_funds_receivable", "debit"): 50_000,
        ("merchant_payable", "credit"): 49_000,
        ("gateway_fee_revenue", "credit"): 1_000,
    }


@pytest.mark.parametrize(
    ("amount", "fee"),
    [
        (1, 0),
        (24, 0),
        (25, 1),
        (74, 1),
        (75, 2),
        (12_345, 247),
        (50_000, 1_000),
        (100_000_000, 2_000_000),
    ],
)
def test_fee_rounds_half_up(amount: int, fee: int) -> None:
    assert FEE_BPS == 200
    assert fee_for(amount) == fee


def test_zero_fee_leg_is_left_out() -> None:
    legs = capture_legs(10)
    assert fee_for(10) == 0
    assert {leg.account for leg in legs} == {"customer_funds_receivable", "merchant_payable"}
    assert_balanced(legs)


def test_refund_returns_fee_in_proportion() -> None:
    # captured 50,000 (fee 1,000). Refund 25,000 gives back half the fee.
    legs = refund_legs(captured=50_000, refunded_before=0, amount=25_000)
    assert _by(legs) == {
        ("merchant_payable", "debit"): 24_500,
        ("gateway_fee_revenue", "debit"): 500,
        ("refunds_payable", "credit"): 25_000,
    }


def test_refunds_in_pieces_return_exactly_the_whole_fee() -> None:
    captured = 12_345
    pieces = [1, 4_000, 3, 5_000, 3_341]
    assert sum(pieces) == captured
    before = 0
    fee_back = 0
    for p in pieces:
        legs = refund_legs(captured, before, p)
        assert_balanced(legs)
        fee_back += _by(legs).get(("gateway_fee_revenue", "debit"), 0)
        before += p
    assert fee_back == fee_for(captured)


def test_refund_more_than_captured_is_rejected() -> None:
    with pytest.raises(ValueError):
        refund_legs(captured=1_000, refunded_before=900, amount=101)


def test_unbalanced_legs_are_rejected() -> None:
    with pytest.raises(UnbalancedPosting):
        assert_balanced([Leg("a", "debit", 5), Leg("b", "credit", 4)])
    with pytest.raises(UnbalancedPosting):
        assert_balanced([Leg("a", "debit", 5)])


@given(
    captured=st.integers(min_value=1, max_value=100_000_000),
    cuts=st.lists(st.integers(min_value=0, max_value=100_000_000), max_size=8),
)
def test_any_split_of_refunds_balances_and_returns_the_whole_fee(
    captured: int, cuts: list[int]
) -> None:
    points = sorted({c % (captured + 1) for c in cuts} | {captured})
    before = 0
    fee_back = 0
    merchant_net = captured - fee_for(captured)
    for point in points:
        piece = point - before
        if piece == 0:
            continue
        legs = refund_legs(captured, before, piece)
        assert_balanced(legs)
        fee_back += _by(legs).get(("gateway_fee_revenue", "debit"), 0)
        merchant_net -= _by(legs).get(("merchant_payable", "debit"), 0)
        before = point
    assert before == captured
    assert fee_back == fee_for(captured)
    assert merchant_net == 0
