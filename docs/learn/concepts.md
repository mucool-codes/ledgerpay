# Concepts

Each concept: what it is in plain words, where it is in this code, and the usual interview
question. Every thread adds to this file. Entries are alphabetical within their thread's
section.

## Foundation

### Alembic migration
A numbered script that moves the database schema forward (and back). The database remembers
which number it is at, so every environment ends up with the same tables.
*Here:* `migrations/versions/0001_initial_schema.py`, run by `alembic upgrade head`.
*Interview:* "How do you change a production schema safely?" Small forward migrations, tested
up and down, applied before the new code that needs them.

### Append-only table
A table where rows can be added but never changed or removed. Mistakes are fixed by adding a
new correcting row, so the history is trustworthy.
*Here:* `ledger_entries`, `ledger_transactions`, `payment_events`, guarded by the
`forbid_change` trigger.
*Interview:* "How do you build an audit trail?" Append-only table plus a trigger or revoked
UPDATE/DELETE rights.

### Deferred constraint trigger
A database rule that is checked when the transaction **commits**, not when each row is
written. Needed when several rows only make sense together.
*Here:* `ledger_entries_balanced` in migration 0001: at commit, debits must equal credits and
there must be at least two entries. Same idea for `refunds_total_guard`.
*Interview:* "Why not check balance in application code?" A bug or a second writer can skip
it; the database cannot be skipped.

### Double-entry ledger
Every movement of money is recorded as equal debits and credits across accounts, so money
never appears or vanishes: it only moves. Example from the spec: capture of Rs 500 with a 2%
fee debits `customer_funds_receivable` 50,000 paise and credits `merchant_payable` 49,000 and
`gateway_fee_revenue` 1,000.
*Here:* tables `ledger_accounts`, `ledger_transactions`, `ledger_entries`; test
`test_balanced_transaction_commits`.
*Interview:* "What is double-entry bookkeeping and why use it in a payment system?"

### Integer money (paise)
Store money as a whole number of the smallest unit (1 rupee = 100 paise) in a `BIGINT`.
*Here:* every `amount` column; `Paise` type in `libs/events/schemas.py` rejects floats and
strings; test `test_money_columns_are_bigint_everywhere`.
*Interview:* "Why not float or decimal for money?"

### Log redaction
Logging code removes values stored under secret-looking names (`api_key`, `secret`,
`authorization`, ...) before the line is written, so a careless log call cannot leak.
*Here:* `redact_secrets` in `libs/common/logging.py`; test in `tests/unit/test_common.py`.
*Interview:* "How do you keep secrets out of logs?"

### Optimistic locking
Each row has a `version`. An update says "change this row only if the version is still N" and
bumps it; if someone else got there first, zero rows change and you retry or fail.
*Here:* `payments.version` (the column exists now; the payments thread uses it).
*Interview:* "Optimistic vs pessimistic locking?"

### Payment state machine
A fixed list of allowed status changes. Anything else is rejected.
*Here:* `check_payment_transition` trigger (last line of defence) in migration 0001; the
payments thread adds the application-level machine returning HTTP 409.
*Interview:* "How do you stop illegal state changes?"

### Schema per owner
One PostgreSQL database, several schemas (namespaces). Here `payments` (money and outbox)
and `webhooks` (delivery log). See ADR 001.

### Testcontainers
A test library that starts real services (here PostgreSQL 16) in throwaway Docker containers,
so tests run against the real thing, not a fake.
*Here:* `tests/integration/conftest.py` (set `TEST_DATABASE_URL` to skip Docker).
*Interview:* "Why not mock the database in tests?"

### Transactional outbox
Instead of writing to the database and then calling Kafka (which can fail between the two),
write the event into an `outbox` table in the **same transaction** as the change. A separate
relay publishes outbox rows later. Duplicates are possible, so consumers must be idempotent.
*Here:* table `payments.outbox`, with `seq` for ordering and a partial index on unpublished
rows. The relay is `services/outbox_relay` (journal 04).
*Interview:* "How do you avoid the dual-write problem?"

### ULID (prefixed IDs)
A 26-character ID made of a millisecond timestamp plus randomness, so IDs sort by creation
time. Ledgerpay prefixes it with the kind: `pay_`, `mer_`, `ref_`.
*Here:* `libs/common/ids.py`; the database checks the prefix with `CHECK (id LIKE 'pay\_%')`.
*Interview:* "UUID vs auto-increment vs ULID?"

## Mock acquirer and test merchant

### Acquirer (and the mock one)
The acquirer is the bank or card network that actually approves a card payment. A payment
gateway talks to it; it does not replace it. Ledgerpay never touches real money, so
`services/mock_acquirer` plays this role and can be told to approve, decline, go slow or
disappear.
*Here:* `services/mock_acquirer/app.py`; contract in `services/mock_acquirer/README.md`.
*Interview:* "What is the difference between a gateway, an acquirer and an issuer?"

### Failure injection
Making a dependency fail on purpose, in a controlled and repeatable way, so the failure
handling code is tested instead of hoped for. Here a request can be forced to decline, hang,
be lost, or error, by probability with a seed or by name (`simulate`).
*Here:* `services/mock_acquirer/config.py`, `/admin/config`, test `test_probabilities_are_seeded_and_reproducible`.
*Interview:* "How do you test a timeout path without waiting for a real outage?"

### Idempotent request id (toward the acquirer)
The gateway sends the same `X-Acquirer-Request-Id` on every retry of one authorization. The
bank remembers the first answer and returns it again, so a retry can never charge twice.
*Here:* `authorize` in `services/mock_acquirer/app.py`; test `test_concurrent_same_id_creates_one_authorization`.
*Interview:* "Why is retrying a payment call dangerous, and how do you make it safe?"

### Late result lookup (timeout is not failure)
When a call times out you do not know whether the bank acted. The safe move is to ask again
by request id. The mock models both cases: `timeout_approved` (the bank did approve; lookup
shows `pending` then `approved`) and `timeout_lost` (nothing happened; lookup is 404).
*Here:* `GET /v1/authorizations/{request_id}`; tests `test_timeout_approved_hangs_then_lookup_shows_late_approval` and `test_timeout_lost_leaves_no_record`.
*Interview:* "A payment call times out. What do you do?"

### Settlement file
A file the bank sends after the fact listing what it actually settled. The reconciler later
compares it with the ledger. The mock produces one (a row per approved authorization with its captured and refunded totals, fed by
the payments side reporting each movement) and can corrupt it on request (missing, wrong
amount, duplicate row) so the reconciler can be shown to catch each.
*Here:* `Store.settlement_csv` in `services/mock_acquirer/store.py`, `/admin/settlement/inject`.
*Interview:* "What is reconciliation and what does it catch that tests do not?"

### Webhook signature (HMAC-SHA256) and replay window
The sender computes a keyed hash of `"<timestamp>.<raw body>"` and sends it in a header. The
receiver recomputes it with the shared secret and compares in constant time, and refuses
timestamps older than 5 minutes so a captured request cannot be replayed later.
*Here:* `tests/merchant_server/signing.py`; tests in `tests/unit/test_signing.py`.
*Interview:* "How does a merchant know a webhook really came from you?"

### Idempotent consumer (exactly once in effect)
Delivery is at least once, so a consumer must tolerate duplicates. The test merchant records
each `event_id` and applies it once, acknowledging repeats without repeating the effect.
*Here:* `webhook` in `tests/merchant_server/app.py`; test `test_duplicate_event_is_acknowledged_but_applied_once`.
*Interview:* "Kafka is at-least-once. How do you avoid double effects?"
### Container health check and `--wait`
A health check is a small command Docker runs inside a container on a timer (for example
`pg_isready`); the container is `healthy` only while it succeeds. `docker compose up --wait`
returns only when every service is healthy, and `depends_on: condition: service_healthy`
uses the same signal to order startup.
*Here:* `infra/docker-compose.yml`, `infra/check_compose_health.sh`, CI job `compose-health`.
*Interview:* "How do you make sure service B starts only after the database is ready?"

## Cloud (stage 7)

### Budget alarm (AWS Budgets)
A rule that watches the month's AWS bill. An alarm only emails you. A budget **action** can also
do something, here stopping the server and the database. Neither is a hard cap: the data is
hours old, and stopped machines still pay for disks and the public IP.
*Here:* `infra/terraform/budget.tf`: email at 50% of 10 USD, automatic stop at 80%, email when
the forecast passes 100%. Credits are left out of the total, or they would hide the spending.
*Interview:* "How do you stop a cloud bill running away?" Alerts, automatic stop actions set
below the limit, small instances, and destroying what is idle.

### CPU credits (burstable servers)
Cheap server types such as `t3` give you a small share of a CPU, plus credits for the time you
use less. Busy periods spend credits. When they run out, you either pay extra or slow down.
*Here:* avoided for the app server by using `c7i-flex.large` (`infra/terraform/variables.tf`,
ADR 013). The small RDS database still works this way.
*Interview:* "Why was your cheap server slow, or its bill higher than its price?" Check its CPU
credits first.

### Elastic IP
A fixed public address you rent from AWS. A normal public IP changes whenever the instance
restarts; an Elastic IP keeps the smoke-test URL stable. AWS charges per hour for any public
IPv4 address.
*Here:* `aws_eip.app` in `infra/terraform/ec2.tf`.

### credential_process (sign-in that renews itself)
A setting in the AWS config file that names a command to run whenever credentials are needed. The
tool runs it again when the old credentials expire, so a long job doesn't stop halfway.
*Here:* Terraform can't read an `aws login` sign-in, and exported credentials last only minutes,
while creating and measuring took over half an hour. See `infra/terraform/README.md`.
*Interview:* "How do you give a tool short-lived credentials for a long job?" Let it ask for new
ones, instead of copying a set that will expire.

### GitHub OIDC (keyless login to AWS)
Instead of storing an AWS access key in GitHub (which can leak and never expires), the workflow
asks GitHub for a short-lived signed token that says "I am repo X, branch Y". AWS is set up to
trust GitHub's signature and hands back temporary credentials, only if the claims match a rule.
*Here:* `infra/terraform/github_oidc.tf` (the rule allows only `main` of this repo) and the
`id-token: write` permission in `.github/workflows/deploy.yml`.
The token names the repository by its permanent ids as well as its name, so someone who later
takes over an old account name is not trusted.
*Interview:* "How does your pipeline authenticate to AWS?" OIDC federation, so there is no
long-lived secret to rotate or leak; the role is limited to one repo and branch.

### Immutable image tag
An image tag that can never be re-pointed. We tag images with the commit SHA and ECR refuses to
overwrite a tag, so "what is running" always maps to exactly one commit.
*Here:* `image_tag_mutability = "IMMUTABLE"` in `ecr.tf`.

### Infrastructure as code and Terraform state
You describe the servers and networks in files; Terraform compares them with what exists and
makes the difference. Its **state file** is its memory of what it created, so it must be shared,
locked and kept private (it can contain secrets).
*Here:* `infra/terraform/`; state in S3 with a DynamoDB lock (`bootstrap/`) so two runs cannot
write at once.
*Interview:* "What is Terraform state and why a remote backend with locking?"

### Private subnet and security group
A subnet with no route to the internet cannot be reached from outside and cannot call out. A
security group is a firewall attached to a resource. The database sits in private subnets and
accepts port 5432 only from the app host's security group.
*Here:* `network.tf`, `rds.tf`.
*Interview:* "How do you keep the database off the internet?"

### SSM Run Command and Parameter Store
Systems Manager lets you run a command on an instance through AWS's API, with no SSH port open
and every run logged. Parameter Store keeps secrets encrypted and hands them out by IAM
permission.
*Here:* the host's role in `ec2.tf`; `infra/scripts/deploy.sh` reads `/ledgerpay/*` at deploy
time; the workflow starts it with `aws ssm send-command`.
*Interview:* "How do you deploy without SSH?" and "Where do secrets live?"

### Smoke test
A tiny check, right after a deploy, that the live system answers at all: `/healthz` (process is
up) and `/readyz` (it can reach database, Redis and Kafka). It is not a full test suite.
*Here:* `infra/scripts/smoke.sh`, the last step of `deploy.yml`. Before it, on the server,
`scripts/smoke_payment.py` takes one real payment and checks the public keys are rejected.

### Seed data
Rows that a script adds so a new local database is useful straight away. Ours includes API keys
that are published in the repository, which is handy on a laptop and an open door on a server.
*Here:* `scripts/seed.py`; `scripts/check_prod_compose.py` fails CI if production could run it.
*Interview:* "How do you keep test data out of production?" Do not rely on a comment: turn it
off in the production config and have CI check the config that would really run.

### Compose override file
A second compose file layered over the first. The base file describes local development; the
prod file swaps built images for ECR images, points at RDS, and sends logs to CloudWatch,
without copying the whole definition.
*Here:* `infra/docker-compose.prod.yml` (`!reset` and `!override` remove or replace base values).

## Payments core

### Best-effort report after commit
Telling another system about something already committed (here: the bank, after a capture)
happens after our transaction, never inside it, so the other system's outage cannot undo our
work. On its own it can lose the message. Saving the intention in the same commit, and letting
a job send whatever is still open, turns "best effort" into "at least once".
*Here:* `services/reports.py`, table `acquirer_reports`; `test_report_resend.py`.
*Interview:* "What if the call to the other system fails after you committed?"

### Cursor pagination
Instead of "page 3" (`OFFSET`), the client sends the id of the last row it saw and asks for
rows after it. Rows added or removed meanwhile cannot make a row repeat or vanish. Works here
because ids are ULIDs, which sort by creation time.
*Here:* `list_payments` in `repositories/payments.py`; test `test_get_and_list_with_filters_and_cursor`.
*Interview:* "Why is OFFSET pagination a problem on a changing table?"

### Idempotency key
A client-chosen string sent with a write. The server remembers the first outcome and returns
the same outcome for retries, so a retry never repeats the side effect (a second charge).
Same key with a different request is an error.
*Here:* `services/idempotency.py`, table `idempotency_keys`; tests in `test_idempotency.py`.
*Interview:* "How would you stop a double charge when a client retries after a timeout?"

### Isolation level (READ COMMITTED)
How much of other transactions' work a transaction can see. READ COMMITTED (Postgres default):
each statement sees what was committed before it started. It allows "read, check, write"
races, so Ledgerpay adds row locks. SERIALIZABLE prevents more but aborts and needs retries.
*Here:* [ADR 003](../adr/003-read-committed-plus-row-locks.md); `test_the_race_the_row_lock_prevents`.
*Interview:* "Which isolation level did you use and why?"

### Lease (claim with an expiry)
A worker takes a job by writing "mine until 12:00:15" on it. If the worker dies, nobody has to
clean up: the time passes and another worker may take it. The work must be safe to repeat.
*Here:* `claim` in `repositories/reports.py` pushes `next_attempt_at` forward;
`idempotency_keys.locked_until` is the same idea.
*Interview:* "A worker crashed holding a job. How does the job get done?"

### Partial index
An index that covers only the rows matching a `WHERE` condition. When a job looks for the few
unfinished rows in a table full of finished ones, it stays small and fast.
*Here:* `acquirer_reports_due_idx` in migration 0003, `outbox_unpublished_idx` in 0001.
*Interview:* "How do you keep a queue table fast as history grows?"

### Property-based testing
Instead of hand-picked examples, state a rule that must always hold ("every posting balances")
and let a tool (Hypothesis) generate hundreds of random inputs, then shrink a failure to the
smallest case.
*Here:* `tests/property/test_ledger_properties.py`, `tests/unit/test_ledger_posting.py`.
*Interview:* "What is a property test and when beats an example test?"

### Rounding half up
When a value falls exactly halfway between two paise, round up. Done with integers
(`(2n + d) // (2d)`), never floats. One rule, written down, so every fee is reproducible.
*Here:* `round_half_up_div` in `libs/ledger/posting.py`; table of examples in `docs/ledger.md`.
*Interview:* "How do you round money, and where does the leftover go?"

### Row lock (SELECT FOR UPDATE)
`SELECT ... FOR UPDATE` reads a row and locks it until your transaction ends; others wanting
the same lock wait. It makes "check then write" safe for that row.
*Here:* `get_payment(..., lock=True)` in `repositories/payments.py`, used by `PaymentService._locked`.
*Interview:* "Pessimistic vs optimistic locking: when each?"

### Timeout reconciliation (the resolver)
When a call to another system times out you do not know whether it worked. Record the intent
first, use a stable request id, and later ask the other side "what happened to request X?"
instead of blindly retrying.
*Here:* `services/resolver.py`; `test_acquirer_timeout.py`.
*Interview:* "A payment call timed out. Did the customer get charged?"

## Redis and hardening (stage 4)

### Atomic Lua script (in Redis)
Redis runs a Lua script as one uninterrupted step, so a read, a calculation and a write inside
it cannot interleave with another client's. It is the way to do "check then update" in Redis
safely.
*Here:* `_BUCKET_SCRIPT` in `services/payments_api/ratelimit.py`.
*Interview:* "How do you make a read-modify-write atomic in Redis?"

### Cache-aside with explicit invalidation
Look in the cache first; on a miss read the database and store the result with an expiry. When
the source changes, delete the cache entry yourself instead of waiting for the expiry.
*Here:* `AuthCache` and `revoke_api_key`; only hits are cached, and the entry is keyed by the key's hash.
*Interview:* "What are the two hard problems in caching, and how did you handle invalidation?"

### Circuit breaker
A guard around an unreliable dependency. Closed: calls pass. After too many recent failures it
opens and calls fail at once without touching the dependency. After a pause it half-opens and
lets one probe call through to decide whether to close again.
*Here:* `CircuitBreaker` in `services/payments_api/resilience.py`; `tests/unit/test_circuit_breaker.py`.
*Interview:* "What does a circuit breaker protect, and why not just use timeouts?"

### DNS rebinding
A hostname that points at a public address when you check it and at an internal address when you
use it. Defence: check again right before connecting, and ideally connect to the address you
checked.
*Here:* `post_to_checked_address` in `services/webhook_dispatcher/safe_http.py` checks before each
send and connects to the checked address.
*Interview:* "Why is validating a URL once at registration not enough?"

### Fail open versus fail closed
When a protective component breaks, either let traffic through (open) or block it (closed).
Open favours availability, closed favours safety. Write the choice down per component.
*Here:* the limiter and cache fail open; see ADR 007.
*Interview:* "Your rate limiter's Redis is down. Do you serve requests?"

### Graceful shutdown
On SIGTERM stop accepting new connections, let in-flight requests finish (within a time limit),
then close pools and exit. Without it, a deploy cuts payments off mid-flight.
*Here:* `--timeout-graceful-shutdown 25` in `infra/compose/payments-api.yml`; the lifespan in `main.py`.
*Interview:* "How does a deploy avoid dropping in-flight requests?"

### SSRF (server-side request forgery)
Getting a server to make a request the attacker could not make themselves, typically to an
internal address or the cloud metadata service (`169.254.169.254`), by supplying a URL the server
will fetch. Webhook URLs are exactly that.
*Here:* `libs/common/netguard.py`; `tests/unit/test_netguard.py`.
*Interview:* "A merchant sets their webhook URL to 169.254.169.254. What happens?"

### Token bucket
A bucket holds up to `burst` tokens and refills at `rps` per second; each request takes one;
none left means refuse and say when to retry. Allows bursts while holding a steady average rate.
*Here:* `RateLimiter`; `test_limiter_is_exact_under_concurrency`.
*Interview:* "Token bucket versus fixed window: what goes wrong with a fixed window?"

## Reconciler (stage 6)

### Reconciliation
Comparing two independent records of the same fact and listing every difference, the way you
check a bank statement against your own receipts. Here: the ledger against the payments table,
and our payments against the bank's settlement file. It finds problems; it does not fix them.
*Here:* `services/reconciler/`; tests `tests/integration/reconciler/test_reconciler.py`.
*Interview:* "How do you know the money in your system is right?"

### Consistent snapshot (REPEATABLE READ)
A database transaction mode in which every query sees the data as it was when the transaction
began, even while others commit changes. Reading the payments table and the ledger in one such
transaction means they cannot disagree just because a payment landed in between.
*Here:* `run_reconciliation` in `services/reconciler/job.py`; see ADR 008.
*Interview:* "How do you run a big consistent report on a live database without locking it?"

### Grace window
Leaving out the newest items from a comparison because the other side may not have caught up
yet. Counted in the report so nothing is hidden.
*Here:* `--grace-seconds` and `payments_skipped_recent`.
*Interview:* "How do you avoid false alarms when two systems update at slightly different times?"

### Fail closed
When a check cannot run, the answer is "failed", never "fine". Here exit code 2 means "could
not look", distinct from 0 ("looked, all good") and 1 ("looked, found problems").
*Here:* `run_once` in `services/reconciler/__main__.py`; test `test_cli_exit_codes_and_report_file`.
*Interview:* "What should a monitoring job do when its own data source is down?"

### Exit code as a contract
A command line program tells scripts and CI whether it succeeded through its exit code, so
the Proof thread can run the reconciler after a load test and fail the build on a mismatch.
*Here:* `main` in `services/reconciler/__main__.py`.
*Interview:* "How does a CI step know a custom tool failed?"

### Settlement file (the reconciler's side)
See also "Settlement file" in the mock acquirer section. The reconciler expects one row per
approved authorization, joined on `request_id` (the payment id), and reports missing,
duplicate, wrong-amount, wrong-state, unknown and unexpected rows, each with the payment id.
*Here:* `services/reconciler/settlement.py`.
*Interview:* "Why is a duplicate settlement row a problem?"

## Events (outbox relay, Kafka, webhooks)

### At-least-once delivery and idempotent consumers
Every message is delivered one or more times, never zero. Duplicates happen after crashes, so
the receiver must make a second copy harmless, usually by remembering the event id.
*Here:* the relay may publish a row twice; `Deliverer.handle_payment_event` skips events that
already have a row in `webhooks.webhook_deliveries`; `UNIQUE (event_id, attempt)` is the last guard.
*Interview:* "Is exactly-once delivery possible?" Not across systems; at-least-once plus
idempotent handling gives an exactly-once *effect*.

### Consumer group and offset commit
A consumer group shares a topic's partitions among its members; each partition goes to one
member at a time. The *offset* is a bookmark of how far the group has read. Committing it
after the work is done means a crash re-reads the message instead of skipping it.
*Here:* `run_main_consumer` commits after delivery and recording; `scheduler.py` commits the
retry topic only up to the lowest unfinished message.
*Interview:* "When do you commit offsets, and what goes wrong if you commit too early?"

### Dead-letter queue
A topic for messages that kept failing, so they stop being retried but are not lost and a
person or an API call can deal with them.
*Here:* `webhooks.dlq.v1`, written after attempt 7; re-send goes through a `webhook.resend`
outbox row.
*Interview:* "What do you do with messages you cannot process?"

### Exponential back-off with jitter
Wait longer after each failure (here about 10 s, 1 min, 5 min, 30 min, 2 h, 6 h) and add a
random plus or minus 20% so thousands of failed deliveries do not all retry at the same second.
*Here:* `services/webhook_dispatcher/backoff.py`.
*Interview:* "Why jitter?"

### HMAC webhook signature
A keyed hash (HMAC-SHA256) of `"<timestamp>.<body>"` with a secret shared with the merchant,
sent in `Ledgerpay-Signature`. It shows who sent the body and that it was not changed; the
timestamp inside lets the receiver reject old copies (replay).
*Here:* `services/webhook_dispatcher/signing.py` (`sign`, `verify`).
*Interview:* "How do you secure webhooks? Why a constant-time comparison?"

### Kafka topic, partition and key
A topic is a named log split into partitions; order is guaranteed only inside one partition.
The message key decides the partition, so keying by payment id keeps one payment's events in
order.
*Here:* `payments.events.v1` (6 partitions, key = payment id); `libs/events/topics.py`.
*Interview:* "How do you get ordering in Kafka?"

### SELECT ... FOR UPDATE SKIP LOCKED
Lock the rows you read and silently skip rows another transaction has locked, so several
workers can share one queue table without waiting for each other.
*Here:* `SELECT_BATCH` in `services/outbox_relay/relay.py`, plus a `NOT EXISTS` filter that
keeps per-payment order (ADR 005).
*Interview:* "How do you build a job queue in Postgres?"

### IP pinning with SNI
Connect to an exact IP address you already checked, while telling TLS the original hostname (SNI,
Server Name Indication) so the certificate is still verified against that name.
*Here:* `services/webhook_dispatcher/safe_http.py`; `tests/unit/test_webhook_safe_http.py`.
*Interview:* "You validated the hostname. How do you make sure the connection goes to the address
you validated?"

### Merged configuration (overlays)
Production settings are often a small file layered over the base one. Keys the overlay does not
mention keep their base value, so a "local only" setting reaches production unless it is overridden.
Check the merged result, not the separate files.
*Here:* `infra/docker-compose.prod.yml`; `scripts/check_prod_compose.py`.
*Interview:* "How do you stop a development setting from reaching production?"

## Observability

### Trace context propagation (traceparent)
A *trace* is the story of one request: a tree of timed steps (*spans*) that share one trace id.
Inside one process the id is passed along automatically; between processes it must be sent
with the work. The W3C standard string is `traceparent: 00-<trace id>-<parent span id>-<flags>`.
The receiver builds a child span from it, so both sides appear in one trace.
*Here:* stored in `payments.outbox.traceparent`, copied into the Kafka envelope by the relay,
and never sent to merchants. ADR 009.
*Interview:* "How do you trace through a message queue?"

### Counter, gauge and histogram
Three kinds of metric. A *counter* only goes up (requests served); you graph its rate. A *gauge*
goes up and down (payments waiting now). A *histogram* counts values into buckets ("under 50 ms",
"under 100 ms"), from which percentiles are estimated.
*Here:* all defined in `libs/common/telemetry/metrics.py`.
*Interview:* "Which metric type would you use for queue length? For errors?"

### Label cardinality
Labels split a metric (`route`, `status`). Each distinct combination is a separate time series in
Prometheus's memory, so a label with unlimited values, such as a user id, can bring it down.
*Here:* routes are templates (`/v1/payments/{payment_id}`), unknown URLs share the label
`unmatched`, and attempts above 7 share `8+`.
*Interview:* "Why not add user_id as a label?"

### Percentiles (p50, p95, p99)
p99 = 200 ms means 99 of 100 requests were faster than 200 ms. Averages hide slow requests;
percentiles show them. Percentiles from two servers cannot be averaged, but histogram buckets can
be added and the percentile taken from the sum.
*Here:* the latency panels in the Grafana dashboard use `histogram_quantile`.
*Interview:* "Your average latency is fine but users complain. What do you look at?"

### Span, trace and sampling
A *span* is one timed step with a name and a parent. A *trace* is all spans of one request, drawn
as a tree. *Sampling* keeps only a share of traces to save cost. The first service should decide
and the rest follow, or traces end up with holes.
*Here:* `libs/common/telemetry/tracing.py`; print one with `scripts/show_trace.py`. ADR 010.
*Interview:* "When would you use a trace instead of a metric or a log?"

### Consumer lag
How many messages are in a Kafka topic that a consumer group has not finished: newest offset minus
committed offset. Steady is fine; growing means consumers cannot keep up or have stopped.
*Here:* `ConsumerLagSampler` in `samplers.py`, run by the relay, about the dispatcher.
*Interview:* "Consumer lag is growing. What do you check first?"

## Proof (load and chaos tests)

### Connection pool
Opening a database connection is slow, so a service keeps a few open and lends them out. Too small
and requests queue for one; too large and the database runs out. A connection can die while it
waits, so something must notice before a request uses it.
*Here:* `make_engine` in `libs/common/db.py`; `tests/integration/test_db_pool.py`.
*Interview:* "How do you size a connection pool?" Processes times pool size must fit the database.

### Worker process and the GIL
Python runs one thread of Python code at a time per process (the global interpreter lock). To use
several processor cores, run several processes. They share nothing in memory.
*Here:* `WEB_CONCURRENCY` in `infra/compose/payments-api.yml`; ADR 014.
*Interview:* "Your Python API uses 100% of one core on an 8-core machine. What do you do?"

### Fencing token
A lock with a time limit can end while its owner is still working. A fencing token is a value that
changes every time the lock changes hands; a write that carries an old value is refused.
*Here:* `locked_until` in `services/payments_api/repositories/idempotency.py`; ADR 015.
*Interview:* "Your lock expired but the worker is still running. What can go wrong?"

### Load shedding
When a server is full, it refuses new requests at once and says when to come back, so that the requests
it has accepted can finish. Without it, overload makes a server do less useful work, not just slower work.
*Here:* `services/payments_api/admission.py`.
*Interview:* "Traffic is ten times what you can handle. What should the server do?"

### Open-model load test
New requests start at a fixed rate, whether or not earlier ones are finished. In a closed model a
fixed number of users wait for each answer, so a slow server receives less load and looks better than
it is.
*Here:* `constant-arrival-rate` in `load/payments.js`.
*Interview:* "Why might a load test report good latency on an overloaded server?"

### p50, p95 and p99
Sort all request times. p50 is the middle one; 1 request in 100 is slower than p99. Averages hide the
slow ones, and a shop that sends many requests meets p99 often. In a short run p99 rests on very few
requests: of 600, only the slowest 6. So a short run can show a high p99 by chance.
*Here:* every file in `docs/results/load-*.json`, and `live-load.json` for a short run.
*Interview:* "Why do we look at p99 and not the average?"

### Bottleneck
The part that is full first. Speeding up anything else changes nothing. Find it by measuring what is
busy, not by guessing. When you fix it, the next one appears.
*Here:* `cores_in_use` in each load result; journal 09, section 5.
*Interview:* "Your API is slow. How do you find out why?"

### Chaos test
Break a running system on purpose, then check that it recovered and that nothing was lost. It finds the
bugs that only appear between two steps, for example after sending and before saving.
*Here:* `tests/chaos/`.
*Interview:* "How do you know your system survives a crash?"

### Scheduled job (cron)
A job that a clock starts, not a person or a change. A shared scheduler may start it late or skip it, so
check when it last ran, not only whether the last run passed: a job that never starts never fails.
*Here:* `schedule` in `.github/workflows/load-test.yml`; journal 09d.
*Interview:* "Your nightly job stopped running a week ago. How would you have noticed?"
