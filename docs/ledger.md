# Ledger posting rules

Written before the code (spec ledger rule 4). `libs/ledger` implements exactly this file;
`tests/unit/test_ledger_posting.py` pins every number below.

## Accounts

| Account | Owner | Normal side | Meaning |
| --- | --- | --- | --- |
| `customer_funds_receivable` | platform | debit | Money the acquirer holds for us after a capture, not yet settled to us |
| `merchant_payable` | one per merchant | credit | What the gateway owes the merchant |
| `gateway_fee_revenue` | platform | credit | Our fees |
| `refunds_payable` | platform | credit | Money owed back to cardholders for refunds |
| `acquirer_settlement` | platform | debit | Reserved for the reconciler / settlement stage (not posted by payments core) |
| `rounding` | platform | credit | Named home for any rounding remainder (see below) |

Platform accounts have the fixed ids `acc_PLATFORM_<TYPE>` (same ids `scripts/seed.py`
uses). Each merchant gets one `merchant_payable` account when it is created.

## Money rules

- Integer paise only. No floats, no `Decimal`, anywhere.
- Fee rate is `FEE_BPS = 200` (2.00%). `fee = (amount * FEE_BPS + 5000) // 10000`: round half
  up to the nearest paisa. Example: 50,000 paise gives 1,000; 12,345 paise gives 247
  (246.9 rounds up).
- The merchant's share is always `amount - fee` (subtraction, never a second rounding), so
  fee + merchant share equals the amount exactly. The rounding remainder is therefore always
  0; the `rounding` account exists so that, if a future posting rule produces a remainder,
  it has one named place to go and the books still balance.
- Entries have `amount > 0` (a database CHECK). A posting leg that would be 0 is left out.

## Capture of `A` paise (one capture per payment)

| Side | Account | Amount |
| --- | --- | --- |
| debit | `customer_funds_receivable` | A |
| credit | `merchant_payable` | A - fee |
| credit | `gateway_fee_revenue` | fee |

Spec example: A = 50,000 gives debit 50,000, credit 49,000, credit 1,000.
A capture of less than the authorized amount (a partial capture) posts the same shape for the
captured amount; the unused authorization is simply released and posts nothing.

## Refund of `R` paise (many refunds per payment, total never above the captured amount)

The fee is given back in proportion, computed on the **running total** so the pieces always
add up to the original fee, whatever order and sizes the refunds come in:

```
fee_total           = fee(captured)
fee_returned_after  = round_half_up(fee_total * refunded_after / captured)
fee_returned_before = round_half_up(fee_total * refunded_before / captured)
fee_back            = fee_returned_after - fee_returned_before   (>= 0)
merchant_back       = R - fee_back
```

| Side | Account | Amount |
| --- | --- | --- |
| debit | `merchant_payable` | R - fee_back |
| debit | `gateway_fee_revenue` | fee_back |
| credit | `refunds_payable` | R |

When `refunded_after = captured`, `fee_returned_after = fee_total`, so a fully refunded
payment nets exactly zero in both `merchant_payable` and `gateway_fee_revenue`.

## Payouts

Not part of payments core. When payouts arrive they get their own section here first.

## Corrections

Entries are never updated or deleted. A mistake is fixed with a new transaction of kind
`reversal` that posts the opposite legs.

## Balances

An account balance is computed from entries (`credits - debits` for credit-normal accounts,
`debits - credits` for debit-normal). There is no cached balance column, so there is nothing
to drift and nothing to lock.

`GET /v1/balance` for a merchant returns:
- `available`: the merchant's `merchant_payable` balance (everything captured, net of fees and
  refunds; there are no payouts yet),
- `pending`: the sum of `amount` of the merchant's payments still in `authorized` (money that
  may still be captured). This one comes from the payments table, because an authorization
  is not yet a ledger event.
