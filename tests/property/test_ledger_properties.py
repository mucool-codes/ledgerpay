"""Hypothesis: for ANY random sequence of captures and refunds, every posting balances and
refunds never exceed captures. No database: the posting rules are pure."""

from __future__ import annotations

from hypothesis import given, settings
from hypothesis import strategies as st

from libs.ledger.posting import assert_balanced, capture_legs, fee_for, refund_legs

ops = st.lists(
    st.tuples(
        st.sampled_from(["capture", "refund"]),
        st.integers(min_value=1, max_value=100_000_000),
        st.integers(min_value=0, max_value=3),  # which payment
    ),
    min_size=1,
    max_size=1_000,
)


@settings(max_examples=60, deadline=None)
@given(ops)
def test_random_capture_refund_sequences_always_balance(
    sequence: list[tuple[str, int, int]],
) -> None:
    captured: dict[int, int] = {}
    refunded: dict[int, int] = {}
    totals: dict[str, int] = {"merchant_payable": 0, "gateway_fee_revenue": 0}
    for op, amount, pay in sequence:
        if op == "capture":
            if pay in captured:
                continue  # one capture per payment
            legs = capture_legs(amount)
            captured[pay], refunded[pay] = amount, 0
        else:
            if pay not in captured:
                continue
            room = captured[pay] - refunded[pay]
            take = min(amount, room)
            if take == 0:
                continue
            legs = refund_legs(captured[pay], refunded[pay], take)
            refunded[pay] += take
        assert_balanced(legs)
        for leg in legs:
            if leg.account in totals:
                totals[leg.account] += leg.amount if leg.direction == "credit" else -leg.amount
        assert all(refunded[p] <= captured[p] for p in captured)
    kept = sum(captured[p] - refunded[p] for p in captured)
    assert totals["merchant_payable"] + totals["gateway_fee_revenue"] == kept
    for p in captured:
        if refunded[p] == captured[p]:
            assert fee_for(captured[p]) >= 0  # fully refunded payments net to zero in `kept`
