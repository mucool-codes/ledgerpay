# Learning log: how to learn Ledgerpay

Written for someone who did not watch the project being built. Read in this order. This file
is updated by every pull request, so it always lists what has actually merged.

## Reading order

1. [`concepts.md`](concepts.md): skim the headings first, so the words are familiar.
2. Journal entries, oldest first (each is one merged pull request):

| # | Entry | What it explains | Status |
| --- | --- | --- | --- |
| 01 | [Foundation: schema and ledger guards](journal/01-foundation-schema-and-guards.md) | The repo layout, every table, and the database rules that make bad money impossible to store | merged with the Foundation PR |
| 02 | [Payments core: API, ledger, idempotency, locks](journal/02-payments-core-api-ledger-idempotency.md) | How a payment moves through the API, how every rupee is posted, and why retries and races cannot double-charge | merged |
| 02b | [Payments core: telling the bank what moved](journal/02-payments-core-reporting-to-the-bank.md) | Why captures, refunds and voids are reported to the acquirer after commit, and what a lost report means | merged |
| 02c | [Payments core: a table that remembers what to tell the bank](journal/02-payments-core-acquirer-reports-table.md) | Why a report is saved in the same commit as the money change | merged |
| 02d | [Payments core: never losing a report to the bank](journal/02-payments-core-resending-reports.md) | The job that sends lost reports, how it survives crashes, and a shutdown bug it uncovered | merged |
| 03 | [Mock acquirer and test merchant](journal/03-mock-acquirer-and-test-merchant.md) | The fake bank (approve, decline, slow, timeout, settlement file) and the fake merchant that verifies webhook signatures and can be told to fail | merged |
| 03b | [Compose health CI job](journal/03-compose-health-ci.md) | How CI proves the whole local Docker stack actually boots and stays healthy | merged |
| 03c | [Acquirer captures, refunds, voids and settlement](journal/03-acquirer-money-movements-and-settlement.md) | How the fake bank learns about captured and refunded money so its settlement file can be compared with the ledger | merged |
| 04 | [Events: outbox relay, Kafka and webhooks](journal/04-events-outbox-kafka-webhooks.md) | How a payment event gets from the database to a merchant's server: relay, Kafka, signing, retries, dead letters | merged |
| 04b | [Checking the webhook address at send time](journal/04-send-time-ssrf-check.md) | Why a URL checked once can still be used against us, how the dispatcher connects only to an address it checked, and a local setting that would have reached production | merged |
| 05 | [Cloud: Terraform, OIDC and the deploy pipeline](journal/05-cloud-terraform-oidc-deploy.md) | How the AWS environment is described in code, how GitHub deploys to it without stored keys, and what it costs to leave on | merged (not applied to AWS yet) |
| 05b | [Cloud: automatic stop near the $10 budget](journal/05-cloud-budget-stop.md) | Why an alarm alone does not limit spending, and how the server and database stop themselves | merged (not applied to AWS yet) |
| 05c | [Cloud: no development keys in production](journal/05-cloud-no-seed-in-production.md) | How the deploy would have published working API keys, why it would not have started at all, and how CI now boots the production config | merged |
| 05d | [Cloud: a server with a predictable price](journal/05-cloud-server-without-cpu-credits.md) | How idle health checks can cost money on a cheap server, and why we changed the server type | merged (not applied to AWS yet) |
| 05e | [Cloud: checking the deploy before paying for it](journal/05-cloud-pre-deploy-check.md) | Four faults that only a real deploy would have shown, and how reading the documentation found them first | merged |
| 05f | [Cloud: the first live run](journal/05-cloud-live-run.md) | Create, deploy by merging, measure and delete, in 37 minutes | merged |
| 06 | [Redis and hardening](journal/06-redis-and-hardening.md) | Rate limits, the API-key cache and revoke, the acquirer circuit breaker, the SSRF guard, graceful shutdown, and the log-secrecy test | merged |
| 07a | [Trace context in the outbox row](journal/07-trace-context-in-the-outbox.md) | How a trace id survives the hand-off from API to relay to dispatcher: one column and one optional envelope field | merged |
| 07 | [Observability: metrics, traces, dashboard](journal/07-observability-metrics-traces-dashboard.md) | How to see what the system is doing: metrics and the Grafana dashboard, and one trace from the API to the merchant's webhook | merged |
| 08 | [Reconciler: does the money add up?](journal/08-reconciler-ledger-and-settlement.md) | The read-only job that checks the ledger against payments and the bank's settlement file, and reports every mismatch with its payment id | merged |
| 09a | [Making the API cheaper per request](journal/09-api-worker-and-pool-fixes.md) | What limited the payments API, the waste removed from every request, and what has to change before it can run as several processes | merged with its own PR |
| 09b | [Two payments for one idempotency key](journal/09-idempotency-under-overload.md) | A bug that only appears when a request is slow and not dead, how 10,000 retrying clients found it, and the fencing token that fixes it | merged with its own PR |
| 09 | [Proof: load tests, a retry storm, killing services](journal/09-load-and-chaos-tests.md) | How every number in the README was measured, how the bottleneck was found, and what the tests broke | merged with its own PR |
| 09c | [Proof: reading the AWS numbers](journal/09-reading-the-live-results.md) | What three one-minute runs can prove, and what they cannot | merged |
| 09d | [Proof: the first weekly run](journal/09-first-weekly-run.md) | What the scheduled test measured, and why a schedule on GitHub is not a clock | this PR |

3. Decisions: [`../adr/`](../adr/). Read an ADR when a journal entry says "see ADR".
   So far: 001 (schemas and database-enforced rules), 002 (one EC2 host and managed
   Postgres), 003 (isolation level and row locks), 004 (idempotency and the three-phase create),
   005 (relay ordering with SKIP LOCKED), 006 (webhook retries, ordering limit, re-send),
   007 (Redis fails open; the breaker is per process), 008 (reconciler: one snapshot, grace
   window, fail closed), 009 (the trace context travels in the outbox row), 010 (traces as log
   lines, and which service measures what), 011 (reports to the bank are queued in the
   database), 012 (stop the servers near the budget), 013 (a server type without CPU
   credits), 014 (API worker processes and idle connection
   checks), 015 (the idempotency lock is a fencing token). The threat model is [`../security.md`](../security.md).
4. Reference: [`../ledger.md`](../ledger.md) (the posting rules with worked numbers) and
   [`../openapi.json`](../openapi.json) (the generated API description).

## After the journal

- [`interview-prep.md`](interview-prep.md): resume lines with their proof, two pitches, 25 questions.
- [`../results/stage-checks.md`](../results/stage-checks.md): every check in the build spec and what proves it.
  The AWS ones come from one live run on 2026-12-25.

## How an entry is laid out

What was built; why it was designed that way; concepts used; code walkthrough; what went
wrong and how it was fixed; check it yourself; five interview questions.
