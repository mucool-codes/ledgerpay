"""Reconciler rules with no database: the judging code is pure, so each rule gets a test."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest
from hypothesis import given
from hypothesis import strategies as st

from libs.ledger.posting import capture_legs, refund_legs
from services.reconciler.__main__ import seconds_until
from services.reconciler.ledger_checks import check_payment, check_totals, expected_net
from services.reconciler.models import Mismatch, PaymentFacts, Report
from services.reconciler.settlement import (
    SettlementFormatError,
    compare_settlement,
    parse_settlement,
)

NOW = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
OLD = NOW - timedelta(hours=1)


def captured(**over: object) -> PaymentFacts:
    """A healthy captured payment of 50,000 paise: fee 1,000, merchant 49,000."""
    base = PaymentFacts(
        id="pay_1",
        merchant_id="mer_1",
        status="captured",
        amount=50_000,
        captured_amount=50_000,
        refunded_amount=0,
        acquirer_ref="acq_1",
        updated_at=OLD,
        capture_txns=1,
        capture_receivable_debit=50_000,
        merchant_net=49_000,
        fee_net=1_000,
    )
    return replace(base, **over)  # type: ignore[arg-type]


def kinds(found: list[Mismatch]) -> set[str]:
    return {m.kind for m in found}


# ---------------------------------------------------------------- ledger rules


def test_a_healthy_payment_has_no_mismatch() -> None:
    assert check_payment(captured()) == []


def test_the_spec_example_is_the_expected_net() -> None:
    assert expected_net(50_000, 0) == (49_000, 1_000)
    assert expected_net(0, 0) == (0, 0)


@given(
    captured=st.integers(1, 100_000_000),
    cuts=st.lists(st.integers(0, 100_000_000), max_size=6),
)
def test_expected_net_equals_what_the_posting_rules_post(captured: int, cuts: list[int]) -> None:
    """The reconciler's closed-form expectation matches leg-by-leg posting for any refund
    sequence, so it cannot drift from ``libs.ledger.posting``."""
    merchant = fee = 0
    for leg in capture_legs(captured):
        sign = 1 if leg.direction == "credit" else -1
        if leg.account == "merchant_payable":
            merchant += sign * leg.amount
        if leg.account == "gateway_fee_revenue":
            fee += sign * leg.amount
    refunded = 0
    for cut in cuts:
        amount = min(cut, captured - refunded)
        if amount <= 0:
            continue
        for leg in refund_legs(captured, refunded, amount):
            sign = 1 if leg.direction == "credit" else -1
            if leg.account == "merchant_payable":
                merchant += sign * leg.amount
            if leg.account == "gateway_fee_revenue":
                fee += sign * leg.amount
        refunded += amount
    assert expected_net(captured, refunded) == (merchant, fee)


@pytest.mark.parametrize(
    ("change", "expected_kinds"),
    [
        ({"capture_txns": 2}, {"duplicate_capture"}),
        ({"capture_receivable_debit": 49_000}, {"capture_ledger_mismatch"}),
        ({"capture_receivable_debit": 0, "capture_txns": 0, "merchant_net": 0, "fee_net": 0},
         {"capture_ledger_mismatch", "merchant_balance_mismatch", "fee_mismatch"}),
        ({"merchant_net": 48_000}, {"merchant_balance_mismatch"}),
        ({"fee_net": 999}, {"fee_mismatch"}),
        ({"foreign_merchant_entries": 1}, {"wrong_merchant_account"}),
        ({"history_has_status": False}, {"status_history_mismatch"}),
        ({"refund_payable_credit": 10}, {"refund_ledger_mismatch"}),
        ({"refunds_total": 10}, {"refund_table_mismatch"}),
    ],
)  # fmt: skip
def test_each_ledger_rule_fires_alone(change: dict[str, object], expected_kinds: set[str]) -> None:
    found = check_payment(captured(**change))
    assert kinds(found) == expected_kinds
    assert all(m.payment_id == "pay_1" for m in found)


@pytest.mark.parametrize(
    ("status", "captured_amount", "refunded", "problem"),
    [
        ("authorized", 0, 0, False),
        ("failed", 0, 0, False),
        ("voided", 0, 0, False),
        ("authorized", 100, 0, True),
        ("captured", 0, 0, True),
        ("captured", 100, 50, True),
        ("partially_refunded", 100, 0, True),
        ("partially_refunded", 100, 100, True),
        ("partially_refunded", 100, 40, False),
        ("refunded", 100, 40, True),
        ("refunded", 100, 100, False),
    ],
)
def test_status_must_agree_with_the_amounts(
    status: str, captured_amount: int, refunded: int, problem: bool
) -> None:
    from services.reconciler.ledger_checks import _state_problem

    f = captured(status=status, captured_amount=captured_amount, refunded_amount=refunded)
    assert (_state_problem(f) is not None) is problem


def test_totals_that_differ_are_reported_without_a_payment_id() -> None:
    assert check_totals(10, 10) == []
    (m,) = check_totals(10, 9)
    assert m.kind == "ledger_out_of_balance" and m.payment_id is None


# ---------------------------------------------------------------- settlement


V2_HEADER = (
    "acquirer_ref,request_id,payment_id,merchant_id,amount,currency,settled_on,"
    "captured_amount,refunded_amount,state\n"
)
LEGACY_HEADER = "acquirer_ref,request_id,payment_id,merchant_id,amount,currency,settled_on\n"
GOOD_ROW = "acq_1,pay_1,,,50000,INR,2026-12-25,50000,0,captured\n"


def compare(csv: str, *payments: PaymentFacts) -> list[Mismatch]:
    rows, bad, _ = parse_settlement(csv)
    found, _ = compare_settlement(rows, list(payments), recent_after=NOW)
    return bad + found


def test_matching_file_is_clean() -> None:
    assert compare(V2_HEADER + GOOD_ROW, captured()) == []


def test_parse_reports_the_format() -> None:
    assert parse_settlement(V2_HEADER + GOOD_ROW)[2] == "v2"
    assert parse_settlement(LEGACY_HEADER)[2] == "legacy"


def test_a_file_without_required_columns_is_an_error_not_a_pass() -> None:
    with pytest.raises(SettlementFormatError):
        parse_settlement("foo,bar\n1,2\n")


def test_a_bad_amount_becomes_a_mismatch_with_its_line() -> None:
    rows, bad, _ = parse_settlement(V2_HEADER + "acq_1,pay_1,,,12.5,INR,x,0,0,captured\n")
    assert rows == []
    assert [m.kind for m in bad] == ["settlement_bad_row"]
    assert bad[0].payment_id == "pay_1" and "line 2" in bad[0].message


def test_missing_row() -> None:
    (m,) = compare(V2_HEADER, captured())
    assert (m.kind, m.payment_id) == ("settlement_missing", "pay_1")


def test_declined_payment_needs_no_row() -> None:
    p = captured(status="failed", captured_amount=0, acquirer_ref=None)
    assert compare(V2_HEADER, p) == []


def test_duplicate_row() -> None:
    found = compare(V2_HEADER + GOOD_ROW + GOOD_ROW, captured())
    assert kinds(found) == {"settlement_duplicate"}
    assert found[0].actual == 2


@pytest.mark.parametrize("field", ["amount", "captured", "refunded"])
def test_wrong_amounts(field: str) -> None:
    row = {
        "amount": "acq_1,pay_1,,,50100,INR,d,50000,0,captured\n",
        "captured": "acq_1,pay_1,,,50000,INR,d,50250,0,captured\n",
        "refunded": "acq_1,pay_1,,,50000,INR,d,50000,5,captured\n",
    }[field]
    (m,) = compare(V2_HEADER + row, captured())
    assert m.kind == "settlement_wrong_amount" and m.payment_id == "pay_1"


def test_state_ref_merchant_and_currency_differences() -> None:
    row = "acq_OTHER,pay_1,,mer_9,50000,USD,d,50000,0,voided\n"
    assert kinds(compare(V2_HEADER + row, captured())) == {
        "settlement_state_mismatch",
        "settlement_ref_mismatch",
        "settlement_merchant_mismatch",
        "settlement_currency_mismatch",
    }


def test_row_for_unknown_payment() -> None:
    (m,) = compare(V2_HEADER + "acq_9,pay_NOPE,,,5,INR,d,0,0,authorized\n")
    assert (m.kind, m.payment_id) == ("settlement_unknown_payment", "pay_NOPE")


def test_bank_approved_but_we_say_failed() -> None:
    p = captured(status="failed", captured_amount=0, acquirer_ref=None)
    (m,) = compare(V2_HEADER + "acq_1,pay_1,,,50000,INR,d,0,0,authorized\n", p)
    assert m.kind == "settlement_unexpected_row"


def test_legacy_file_accepts_authorized_or_captured_amount() -> None:
    p = captured(amount=50_000, captured_amount=30_000)
    ok1 = LEGACY_HEADER + "acq_1,pay_1,,,50000,INR,d\n"
    ok2 = LEGACY_HEADER + "acq_1,pay_1,,,30000,INR,d\n"
    bad = LEGACY_HEADER + "acq_1,pay_1,,,29999,INR,d\n"
    assert compare(ok1, p) == [] and compare(ok2, p) == []
    assert kinds(compare(bad, p)) == {"settlement_wrong_amount"}


def test_recent_payments_are_skipped_and_counted() -> None:
    recent = captured(updated_at=NOW + timedelta(seconds=1))
    rows, _, _ = parse_settlement(V2_HEADER)
    found, skipped = compare_settlement(rows, [recent], recent_after=NOW)
    assert found == [] and skipped == 1


def test_request_id_falls_back_to_payment_id() -> None:
    assert compare(V2_HEADER + "acq_1,,pay_1,,50000,INR,d,50000,0,captured\n", captured()) == []


# ---------------------------------------------------------------- report and schedule


def test_report_counts_and_verdict() -> None:
    r = Report(NOW, NOW, 1, 1, True, 0, "v2", 0, [Mismatch("a", "p", "m"), Mismatch("a", "q", "m")])
    d = r.to_dict()
    assert d["result"] == "fail" and d["mismatches_by_kind"] == {"a": 2}
    assert Report(NOW, NOW, 0, 0, False, 0, "none", 0).to_dict()["result"] == "pass"


def test_nightly_wait_is_until_the_next_02_00_utc() -> None:
    assert seconds_until(datetime(2026, 12, 25, 1, 0, tzinfo=UTC), 2, 0) == 3600
    assert seconds_until(datetime(2026, 12, 25, 3, 0, tzinfo=UTC), 2, 0) == 23 * 3600
    assert seconds_until(datetime(2026, 12, 25, 2, 0, tzinfo=UTC), 2, 0) == 24 * 3600
