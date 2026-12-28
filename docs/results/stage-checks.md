# Every stage check in the spec, and what proves it

Each row is one check from the build spec. "Proven" means there is a test or a saved result file
that anyone can run or open. Anything else says so. Tests run on every pull request (CI); chaos and
load runs are on demand and weekly.

## Stage 1: Core payments and ledger

| Check | Status | Proof |
| --- | --- | --- |
| Create, authorize, capture, void and refund work through the API against the mock acquirer | Proven | `tests/integration/payments_api/test_lifecycle.py`; against the running stack, `load/payments.js` |
| A deferred constraint rejects an unbalanced ledger transaction | Proven | `test_unbalanced_transaction_rejected_at_commit` in `tests/integration/test_schema.py` |
| Random sequences of 1,000 operations always leave every transaction balanced | Proven | `tests/integration/payments_api/test_random_operations.py` (through the API and database); `tests/property/test_ledger_properties.py` (posting rules, Hypothesis) |
| Invalid state transitions return 409 | Proven | `test_invalid_transitions_return_409` in `test_lifecycle.py` |

## Stage 2: Idempotency and concurrency

| Check | Status | Proof |
| --- | --- | --- |
| 1,000 concurrent identical creates with one key make one payment and one ledger transaction | Proven | `test_1000_concurrent_identical_creates_make_one_payment` in `test_idempotency.py` |
| 100 concurrent refunds never exceed the captured amount | Proven | `test_100_parallel_refunds_never_exceed_the_captured_amount` in `test_concurrency.py` |
| Different body returns 422; in progress returns 409 | Proven | `test_same_key_different_body_is_422` and `test_in_progress_returns_409_then_the_result_once_done` in `test_idempotency.py` |
| ADR on isolation level and locking | Proven | [ADR 003](../adr/003-read-committed-plus-row-locks.md) |

## Stage 3: Outbox, Kafka and webhooks

| Check | Status | Proof |
| --- | --- | --- |
| Every state change reaches the test merchant exactly once in effect, in order per payment | Proven, with a limit | `test_every_event_reaches_the_merchant_once_in_order` in `test_events_kafka.py`; every `load-*.json` and `chaos-kill-*.json` counts what the merchant received. The limit: while one event waits for a retry, later events of that payment can arrive first (ADR 006) |
| Merchant down for 10 minutes: events are retried and delivered afterwards | Proven | [`merchant-outage.json`](merchant-outage.json): ten real minutes with the real retry waits; shortened version in `test_merchant_outage_then_recovery_delivers_everything` |
| After 7 failed attempts the event is in the dead-letter topic and can be re-sent | Proven | `test_seven_failed_attempts_end_in_the_dlq` in `test_events_kafka.py`; re-send in `test_webhook_pipeline.py`. The waits are shortened in these tests; the real waits add up to about 8.6 hours |
| Killing the relay or dispatcher mid-run loses no events | Proven | `chaos-kill-outbox-relay.json`, `chaos-kill-webhook-dispatcher.json` and, for the API, `chaos-kill-payments-api.json` |

## Stage 4: Redis, hardening and security

| Check | Status | Proof |
| --- | --- | --- |
| Over the limit gets 429 with Retry-After, and the limit is exact under concurrency | Proven | `test_limiter_is_exact_under_concurrency` and `test_over_limit_gets_429_with_retry_after_and_the_standard_error_shape` in `test_hardening.py` |
| Cache is invalidated on key revoke within one request | Proven | `test_lookup_is_cached_and_revoke_takes_effect_on_the_next_request` in `test_hardening.py` |
| No secret appears in logs | Proven | `tests/integration/payments_api/test_log_secrecy.py` |
| Threat model | Proven | [`docs/security.md`](../security.md) |

## Stage 5: Observability and load testing

| Check | Status | Proof |
| --- | --- | --- |
| One payment can be followed in a single trace from API to webhook | Proven | `infra/check_observability.sh` (runs in CI) and [`trace-one-payment.txt`](trace-one-payment.txt) |
| k6 at 3 fixed rates, p50/p95/p99 and error rate saved | Proven | `load-*.json` (4 rates each) |
| README states the highest rate held, the bottleneck and the fix | Proven | [README](../../README.md), from `load-before.json` and `load-after-*.json` |

## Stage 6: Reconciliation

| Check | Status | Proof |
| --- | --- | --- |
| After a load test, zero mismatches | Proven | the `reconciler` part of every `load-*.json`, `retry-storm.json` and `chaos-kill-*.json`; on AWS, [`live-reconciliation.json`](live-reconciliation.json) (2,457 payments) |
| Injected mismatches are each reported with the payment id | Proven | `test_injected_settlement_mismatch_names_the_payment` in `tests/integration/reconciler/test_reconciler.py` |

## Stage 7: AWS, Terraform and CI/CD

| Check | Status | Proof |
| --- | --- | --- |
| `terraform apply` from empty builds a working environment; `make destroy` removes it | Proven | 44 resources created in 8 minutes 21 seconds and all destroyed in 1 minute 59 seconds on 2026-12-25, with no errors ([journal 05f](../learn/journal/05-cloud-live-run.md)) |
| A merge to main deploys automatically and the smoke test passes on the live URL | Proven | [The deploy of `8b2399d`](https://github.com/mucool-codes/ledgerpay/actions/runs/51775723308), started by the merge of PR 23 |
| Pull requests cannot merge with failing checks | Proven | GitHub refuses a merge to `main` until all eight checks pass, for administrators too (branch protection, checked with `gh api repos/mucool-codes/ledgerpay/branches/main`) |

## Goals

| Goal | Status | Proof |
| --- | --- | --- |
| Zero duplicate charges under 10,000 concurrent retried requests | Proven, after a fix | [`retry-storm.json`](retry-storm.json). The first run, [`retry-storm-before.json`](retry-storm-before.json), failed and led to ADR 015 |
| Weekly load test posts its numbers | Proven | [The first scheduled run](https://github.com/mucool-codes/ledgerpay/actions/runs/52292637886), 2026-12-28, posted its numbers and passed. GitHub started it 8 hours 44 minutes late ([journal 09d](../learn/journal/09-first-weekly-run.md)) |
| p50/p95/p99 at a stated rate on AWS | Measured at 5, 10 and 20 payments/s, all within the target. One run of 60 seconds each, from a laptop over the internet; the limit was not looked for | [`live-load.json`](live-load.json), [`live-cpu.json`](live-cpu.json) |
