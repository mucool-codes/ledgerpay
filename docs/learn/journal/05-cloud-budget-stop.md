# 05b. Cloud: automatic stop near the $10 budget

Thread: Cloud (stage 7). Follows [05](05-cloud-terraform-oidc-deploy.md).
**Status: validated offline, not applied to AWS**, so the stop itself has never fired.

## 1. What was built

The monthly budget is now 10 USD. When usage reaches 8 USD, AWS stops the server and the
database by itself, as well as sending an email.

## 2. Why it was designed this way

An email does not limit spending, and AWS's own spend limit starts at 20 USD on a paid plan, while
this project is on the Free plan. Stopping is reversible and keeps
the data; an automatic destroy would not. The stop is at 80% because budget data arrives hours
late. Full reasoning: [ADR 008](../../adr/008-budget-stop-instead-of-alarm-only.md).

## 3. Concepts used

[Budget alarm](../concepts.md#budget-alarm-aws-budgets),
[infrastructure as code](../concepts.md#infrastructure-as-code-and-terraform-state).

## 4. Code walkthrough

All in `infra/terraform/budget.tf`, in the order things happen:

1. `aws_budgets_budget.monthly` adds up the month's usage, before credits.
2. `aws_budgets_budget_action.stop` exists twice, for EC2 and RDS. At `budget_stop_percent` it
   runs AWS's ready-made stop documents through Systems Manager.
3. `aws_iam_role.budget_stop` is the identity AWS Budgets uses. Its policy allows stopping those
   two instances and nothing else.

## 5. What went wrong and how it was fixed

- **The first version could not limit anything.** It only emailed, which became obvious when
  Mukul asked for a spending limit rather than an alarm.
- **It would also have stayed silent on a new account.** The budget did not exclude credits, so
  free credits could have cancelled out the usage it was meant to watch. Found in review, before
  any deploy.

## 6. Check it yourself

`make tf-validate` should print `Success! The configuration is valid.` twice. After an apply, the
AWS console shows two actions under Billing, Budgets, `ledgerpay-monthly`.

## 7. Interview questions

1. **Does an AWS budget stop spending?** Not by itself. It emails; an action must be attached.
2. **Why trigger at 80%?** The data is refreshed only up to three times a day, so a trigger at
   100% would fire after the limit had passed.
3. **Why stop and not destroy?** A stop can be undone. An automatic delete of a database cannot.
4. **What still costs money after the stop?** Disks, the public IP, and RDS again after seven
   days, when AWS restarts it.
5. **Why leave credits out of the total?** They would keep it near zero, so nothing would fire.
