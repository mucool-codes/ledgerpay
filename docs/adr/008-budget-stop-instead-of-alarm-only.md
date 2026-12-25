# ADR 008: Stop the servers near the budget, not only email about it

Status: accepted (cloud thread). Not yet exercised on a real AWS account.

## Context

Mukul set a spending limit of 10 USD a month. The first version of `budget.tf` only sent emails,
which limits nothing if nobody reads them. Mukul's AWS project offers its own spend limit, but
when checked on 2026-12-25 it started at 20 USD and needed the paid plan. The project is on the
Free plan, where usage draws down credits instead of being charged, so today this limit mainly
protects the credits.

## Options considered

| Option | Why not (or why) |
| --- | --- |
| Emails only | Spending continues until a person acts. |
| Lambda that runs `terraform destroy` | Ends all cost, but needs a very powerful role, and could delete the database without anyone asking. |
| The AWS project spend limit | A real stop, but 20 USD is the minimum and it needs the paid plan. Worth turning on as well if the project is ever upgraded. |
| **AWS Budgets actions that stop EC2 and RDS** | Chosen. Built in, reversible, keeps the data, and the first two action-enabled budgets are [free](https://aws.amazon.com/aws-cost-management/aws-budgets/pricing/). |

## Decision

- Email at 50% actual, stop EC2 and RDS automatically at 80% actual, email at 100% forecast.
- 80%, not 100%, because budget data is refreshed only
  [up to three times a day](https://docs.aws.amazon.com/cost-management/latest/userguide/budgets-managing-costs.html).
- Credits and refunds are excluded, so free credits do not hide usage and delay the stop. The
  limit therefore applies to usage at list price, even while credits are paying for it.
- The role used can only stop these two instances. It cannot start or delete anything.

## Consequences

- **Still not a hard cap.** Disks, the public IP and anything else in the account keep billing
  after the stop. AWS also restarts a stopped RDS instance after seven days. After a stop email,
  run `make destroy`.
- The live URL goes down when the stop fires, even in the middle of a demo. To resume, raise
  `budget_limit_usd` and start both instances again.
